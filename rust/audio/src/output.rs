use oboe::{
    AudioOutputCallback, AudioOutputStream, AudioStream, AudioStreamAsync, AudioStreamBuilder,
    DataCallbackResult, Output, PerformanceMode, SharingMode, Stereo,
};
use std::sync::atomic::{AtomicU32, AtomicU64, Ordering};
use std::sync::Arc;
use crate::route_mute::{shared_route_mute, RouteMute};
use crate::output_queue::{self, FrameReceiver, FrameSender, FlushError, SendError};
use std::time::Duration;

pub struct AudioPlayerCallback {
    receiver: Arc<FrameReceiver>,
    // f32 armazenado como bits para poder ser lido sem lock no callback
    // de audio em tempo real (chamado pelo Oboe, nao deve bloquear).
    volume_bits: Arc<AtomicU32>,
    // F4: incrementado sempre que o canal
    // esta vazio no momento em que o callback do Oboe pede amostras — antes disto, o fill de
    // silencio abaixo (`unwrap_or(0.0)`) era um underrun completamente invisivel na telemetria.
    underrun_count: Arc<AtomicU64>,
    route_mute: Arc<RouteMute>,
    output_generation: u64,
}

impl AudioOutputCallback for AudioPlayerCallback {
    type FrameType = (f32, Stereo);

    fn on_audio_ready(
        &mut self,
        _audio_stream: &mut dyn oboe::AudioOutputStreamSafe,
        audio_data: &mut [(f32, f32)],
    ) -> DataCallbackResult {
        let volume = f32::from_bits(self.volume_bits.load(Ordering::Relaxed));
        self.receiver.render(audio_data, volume, &self.underrun_count, |frames| {
            let slice = unsafe { std::slice::from_raw_parts_mut(frames.as_mut_ptr() as *mut f32, frames.len() * 2) };
            self.route_mute.silence(self.output_generation, slice);
        });

        DataCallbackResult::Continue
    }
}

pub struct AudioOutput {
    stream: AudioStreamAsync<Output, AudioPlayerCallback>,
    sender: FrameSender,
    receiver: Arc<FrameReceiver>,
    volume_bits: Arc<AtomicU32>,
    underrun_count: Arc<AtomicU64>,
    route_mute: Arc<RouteMute>,
}

impl AudioOutput {
    pub fn new() -> Result<Self, oboe::Error> {
        let (sender, receiver) = output_queue::queue(24000); // 0.5 sec of stereo frames
        let receiver = Arc::new(receiver);
        let volume_bits = Arc::new(AtomicU32::new(1.0f32.to_bits()));
        let underrun_count = Arc::new(AtomicU64::new(0));
        let route_mute = shared_route_mute();
        // First construction consumes a pre-open lease; replacements revoke it.
        let output_generation = route_mute.register_output();
        let callback = AudioPlayerCallback {
            receiver: receiver.clone(),
            volume_bits: volume_bits.clone(),
            underrun_count: underrun_count.clone(),
            route_mute: route_mute.clone(),
            output_generation,
        };

        let builder = AudioStreamBuilder::default();
        let stream = builder
            .set_direction::<Output>()
            .set_performance_mode(PerformanceMode::LowLatency)
            .set_sharing_mode(SharingMode::Exclusive)
            .set_format::<f32>()
            .set_channel_count::<Stereo>()
            .set_sample_rate(48000)
            .set_usage(oboe::Usage::Media)
            .set_content_type(oboe::ContentType::Music)
            .set_callback(callback)
            .open_stream()?;

        Ok(Self {
            stream,
            sender,
            receiver,
            volume_bits,
            underrun_count,
            route_mute,
        })
    }

    pub fn push_samples(&mut self, samples: &[f32]) {
        let sender = self.sender.current_generation();
        for frame in crate::stereo_frames::frames(samples) {
            loop {
                match sender.try_send(frame) {
                    Ok(()) => break,
                    Err(SendError::Full) => std::thread::sleep(Duration::from_millis(1)),
                    Err(_) => return,
                }
            }
        }
    }

    pub fn flush(&self) -> Result<(), FlushError> {
        self.route_mute.invalidate_reason(2);
        self.receiver.flush(Duration::from_millis(250))
    }

    pub fn get_buffered_samples(&self) -> usize {
        self.sender.len() * 2
    }

    pub fn get_sender(&self) -> FrameSender {
        self.sender.current_generation()
    }

    pub fn set_volume(&self, volume: f32) {
        self.volume_bits
            .store(volume.clamp(0.0, 1.0).to_bits(), Ordering::Relaxed);
    }

    pub fn get_volume(&self) -> f32 {
        f32::from_bits(self.volume_bits.load(Ordering::Relaxed))
    }

    /// F4: contador cumulativo de underruns (canal vazio quando o Oboe pediu amostras).
    pub fn get_underrun_count(&self) -> u64 {
        self.underrun_count.load(Ordering::Relaxed)
    }

    pub fn start(&mut self) -> Result<(), oboe::Error> {
        self.stream.start()
    }

    pub fn pause(&mut self) -> Result<(), oboe::Error> {
        self.route_mute.invalidate_reason(3);
        self.stream.pause()
    }

    pub fn stop(&mut self) -> Result<(), oboe::Error> {
        self.route_mute.invalidate_reason(4);
        self.stream.stop()
    }

    /// Internal only; no JNI/UI activation. Caller owns authenticated binding
    /// and must stop the remote receiver before releasing the mute.
    pub fn route_mute(&self) -> &RouteMute { &self.route_mute }
}
