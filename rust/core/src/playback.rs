use crate::audio_decoder::AudioDecoder;
use crate::decoder::HwDecoder;
use crate::demuxer::Demuxer;
use crate::sync::SyncManager;
use crate::texture::TextureOutput;
use audio::output::AudioOutput;
use ndk::media::media_format::MediaFormat;
use std::collections::VecDeque;
use std::sync::atomic::{AtomicI32, AtomicI64, AtomicU32, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

const SCHEDULED_START_STATUS_NONE: i32 = 0;
const SCHEDULED_START_STATUS_ARMED: i32 = 1;
const SCHEDULED_START_STATUS_AUTHORIZED: i32 = 2;
const SCHEDULED_START_STATUS_RELEASED: i32 = 3;
const SCHEDULED_START_STATUS_FAILED: i32 = -1;
const SCHEDULED_START_STATUS_STALE: i32 = -2;
const SCHEDULED_START_POLL_SLICE: Duration = Duration::from_millis(50);
const LIVE_PREBUFFER_MAX_PACKETS: usize = 64;
const LIVE_PREBUFFER_MAX_BYTES: usize = 8 * 1024 * 1024;

/// Settle a paused seek directly from the audio callback. The demux thread can
/// be waiting inside a network read after it has handed off the prefix, so it
/// must not be the only thread that can publish the final landing seal.
fn record_audio_reset_and_update(
    playing: &Mutex<bool>,
    landing: &Mutex<media_logic::seek_landing::SeekLanding>,
    epoch: u64,
) -> bool {
    let playing = playing.lock().unwrap();
    let mut landing = landing.lock().unwrap();
    landing.reset_audio_and_update(epoch, *playing)
}

fn record_video_candidate_and_update(
    playing: &Mutex<bool>,
    landing: &Mutex<media_logic::seek_landing::SeekLanding>,
    epoch: u64,
    request_id: u64,
    target: f64,
    pts: f64,
) -> (bool, bool) {
    let playing = playing.lock().unwrap();
    let mut landing = landing.lock().unwrap();
    let sealed = landing.land_and_update(epoch, request_id, target, pts, *playing);
    let candidate = landing.status(request_id)
        & media_logic::seek_landing::STATUS_VIDEO_CANDIDATE != 0;
    (candidate, sealed)
}

#[derive(Clone, Copy)]
struct ScheduledPlaybackPlan {
    request_id: i64,
    deadline_monotonic_ns: i64,
    target_position_sec: f64,
    authorized: bool,
}

/// A preloaded movie stays paused until both the server authorizes this exact
/// request and its client-monotonic release deadline arrives. Kotlin plans in
/// System.nanoTime; Android is expected to map that to bionic CLOCK_MONOTONIC,
/// but the cross-layer clock relationship still needs on-device qualification.
struct ScheduledPlaybackRelease {
    pending: Mutex<Option<ScheduledPlaybackPlan>>,
    changed: Condvar,
    request_id: AtomicI64,
    status: AtomicI32,
}

impl ScheduledPlaybackRelease {
    fn new() -> Self {
        Self {
            pending: Mutex::new(None),
            changed: Condvar::new(),
            request_id: AtomicI64::new(0),
            status: AtomicI32::new(SCHEDULED_START_STATUS_NONE),
        }
    }

    fn arm(&self, request_id: i64, deadline_monotonic_ns: i64,
           target_position_sec: f64) -> i32 {
        if request_id <= 0 || !target_position_sec.is_finite() ||
                !(0.0..1.0e9).contains(&target_position_sec) {
            return SCHEDULED_START_STATUS_FAILED;
        }
        let Some(now_ns) = android_monotonic_ns() else {
            return SCHEDULED_START_STATUS_FAILED;
        };
        if deadline_monotonic_ns <= now_ns {
            return SCHEDULED_START_STATUS_FAILED;
        }
        let mut pending = self.pending.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(existing) = *pending {
            if existing.request_id == request_id &&
                    existing.deadline_monotonic_ns == deadline_monotonic_ns &&
                    existing.target_position_sec == target_position_sec {
                return self.status.load(Ordering::SeqCst);
            }
            return SCHEDULED_START_STATUS_FAILED;
        }
        self.request_id.store(request_id, Ordering::SeqCst);
        self.status.store(SCHEDULED_START_STATUS_ARMED, Ordering::SeqCst);
        *pending = Some(ScheduledPlaybackPlan {
            request_id,
            deadline_monotonic_ns,
            target_position_sec,
            authorized: false,
        });
        self.changed.notify_all();
        SCHEDULED_START_STATUS_ARMED
    }

    fn authorize(&self, request_id: i64) -> bool {
        let mut pending = self.pending.lock().unwrap_or_else(|e| e.into_inner());
        let Some(plan) = pending.as_mut() else { return false; };
        if plan.request_id != request_id { return false; }
        plan.authorized = true;
        self.status.store(SCHEDULED_START_STATUS_AUTHORIZED, Ordering::SeqCst);
        self.changed.notify_all();
        true
    }

    fn cancel(&self, request_id: Option<i64>) {
        let mut pending = self.pending.lock().unwrap_or_else(|e| e.into_inner());
        let current_request = (*pending).map(|plan| plan.request_id)
            .unwrap_or_else(|| self.request_id.load(Ordering::SeqCst));
        let matches = request_id.map_or(true, |expected| current_request == expected);
        if matches {
            *pending = None;
            self.status.store(SCHEDULED_START_STATUS_NONE, Ordering::SeqCst);
            self.changed.notify_all();
        }
    }

    fn status_for(&self, request_id: i64) -> i32 {
        if request_id <= 0 || self.request_id.load(Ordering::SeqCst) != request_id {
            return SCHEDULED_START_STATUS_STALE;
        }
        self.status.load(Ordering::SeqCst)
    }

    fn release_if_current(&self, plan: ScheduledPlaybackPlan, release: impl FnOnce() -> bool) {
        let _pending = self.pending.lock().unwrap_or_else(|e| e.into_inner());
        if self.request_id.load(Ordering::SeqCst) == plan.request_id &&
                self.status.load(Ordering::SeqCst) == SCHEDULED_START_STATUS_AUTHORIZED {
            let released = release();
            self.status.store(
                if released { SCHEDULED_START_STATUS_RELEASED }
                else { SCHEDULED_START_STATUS_NONE },
                Ordering::SeqCst);
            self.changed.notify_all();
        }
    }

    fn wait_for_due(&self) -> Option<ScheduledPlaybackPlan> {
        let mut pending = self.pending.lock().unwrap_or_else(|e| e.into_inner());
        loop {
            let Some(plan) = *pending else {
                let (next, timeout) = self.changed.wait_timeout(
                    pending, SCHEDULED_START_POLL_SLICE)
                    .unwrap_or_else(|e| e.into_inner());
                pending = next;
                if timeout.timed_out() { return None; }
                continue;
            };
            if !plan.authorized {
                let (next, _) = self.changed.wait_timeout(
                    pending, SCHEDULED_START_POLL_SLICE)
                    .unwrap_or_else(|e| e.into_inner());
                drop(next);
                return None;
            }
            let Some(now_ns) = android_monotonic_ns() else {
                *pending = None;
                self.status.store(SCHEDULED_START_STATUS_FAILED, Ordering::SeqCst);
                self.changed.notify_all();
                return None;
            };
            if now_ns < plan.deadline_monotonic_ns {
                let remaining_ns = (plan.deadline_monotonic_ns - now_ns) as u64;
                let wait = Duration::from_nanos(remaining_ns).min(SCHEDULED_START_POLL_SLICE);
                let (next, _) = self.changed.wait_timeout(pending, wait)
                    .unwrap_or_else(|e| e.into_inner());
                drop(next);
                return None;
            }
            *pending = None;
            return Some(plan);
        }
    }
}

fn android_monotonic_ns() -> Option<i64> {
    let mut value = std::mem::MaybeUninit::<libc::timespec>::zeroed();
    if unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, value.as_mut_ptr()) } != 0 {
        return None;
    }
    let value = unsafe { value.assume_init() };
    if !(0..1_000_000_000).contains(&(value.tv_nsec as i64)) { return None; }
    let total = (value.tv_sec as i128)
        .checked_mul(1_000_000_000)?
        .checked_add(value.tv_nsec as i128)?;
    i64::try_from(total).ok()
}

// P-05: tid das 3 threads do pipeline,
// reportado pra C++ registrar como thread critica ao runtime XR via
// xrSetAndroidApplicationThreadKHR (rust/bridge/src/lib.rs expoe getters que leem estas
// estaticas — C++ e o unico com acesso ao XrSession, entao o registro em si acontece la; aqui
// so publicamos o tid). 0 = a thread ainda nao subiu.
pub static DEMUX_THREAD_TID: AtomicI32 = AtomicI32::new(0);
pub static VIDEO_THREAD_TID: AtomicI32 = AtomicI32::new(0);
pub static AUDIO_THREAD_TID: AtomicI32 = AtomicI32::new(0);

/// RAM total do dispositivo em bytes, reportada uma vez pelo lado Kotlin
/// (`ActivityManager.MemoryInfo.totalMem`, ver `set_device_total_memory_bytes`
/// na bridge) — usada pelo `buffer_gate` para escalar o teto do buffer
/// profundo pausado (ver `media_logic::buffer_gate::paused_byte_ceiling_for_device`)
/// em vez de um numero fixo, entao um aparelho futuro com menos/mais RAM que o Quest 3
/// recebe automaticamente um teto proporcionalmente menor/maior (dentro dos
/// limites min/max do `buffer_gate`). `0` = ainda nao reportado (ex.: um
/// load_at() disparado antes do primeiro report, ou plataforma nao-Android
/// nos testes) — `paused_byte_ceiling_for_device` trata isso caindo no valor
/// fixo pre-existente.
pub static DEVICE_TOTAL_MEMORY_BYTES: AtomicU64 = AtomicU64::new(0);

const LATE_FRAME_RENDER_SKIP_SEC: f64 = 0.1;

/// Quando o proximo pacote de video ja nasce mais atrasado que isto em
/// relacao ao master_clock, pacotes nao-chave sao descartados sem decodificar
/// ate a proxima keyframe (ver video_thread). Sem isso, um atraso persistente
/// (decode mais lento que o exigido pela velocidade pedida, ex: 2x em 8K60,
/// onde o hardware ja decodifica perto do limite em 1x) nunca se recupera —
/// LATE_FRAME_RENDER_SKIP_SEC so descarta no render, sem reduzir o backlog,
/// entao o atraso so cresce e trava no ultimo frame renderizado pra sempre.
const CATCH_UP_SKIP_THRESHOLD_SEC: f64 = 0.5;

/// Quantas vezes seguidas a thread de demux tenta retomar perto da ultima
/// posicao de video conhecida (em vez de reiniciar do byte 0 do arquivo)
/// apos um erro de leitura, antes de cair pro ultimo recurso (seek pro
/// inicio). Achado desta sessao (analise de sessoes de telemetria com
/// stalls de dezenas de segundos via SFTP):
/// o codigo anterior reiniciava do ZERO em QUALQUER erro de leitura —
/// inclusive um soluco transitorio de rede plenamente normal (confirmado
/// via rust/protocols/src/bin/speed_test.rs: o link real oscila mas nunca
/// fica parado por segundos numa leitura sequencial simples) — e o loop da
/// thread de demux nao tinha backoff nenhum, entao uma rede ruim persistente
/// virava "reinicia do zero -> falha nas mesmas condicoes -> reinicia do
/// zero de novo" repetidamente, cada volta custando ate ~20s so no retry
/// interno do cliente SFTP (ver SFTP_READ_TIMEOUT/SFTP_CONNECT_TIMEOUT em
/// rust/protocols/src/sftp/mod.rs). Alem do freeze, isso fazia o video
/// voltar pro comeco de forma invisivel na telemetria (o seek(0,..) direto
/// no AVFormatContext nao passa pelo canal DemuxCommand::SeekTo, entao nem
/// seek_latency_ms nem a epoch da sessao refletiam o que aconteceu).
const READ_ERROR_MAX_RESUME_ATTEMPTS: u32 = 3;

/// Base e teto do backoff com jitter entre tentativas de retomada apos erro
/// de leitura (ver `media_logic::retry_backoff::backoff_with_jitter`). O
/// cliente de rede (SFTP/SMB/etc.) ja tem seu proprio retry/reconnect
/// interno com timeouts de varios segundos (ver comentario acima) — este
/// backoff extra e so uma protecao barata contra um erro que por algum
/// outro motivo volte instantaneamente (ex.: arquivo local corrompido), pra
/// nao girar a thread de demux num loop apertado sem ceder CPU. Substituiu
/// o antigo delay fixo de 400ms: sem jitter, sessoes diferentes se
/// recuperando do mesmo problema de rede (ex.: Wi-Fi caiu pra varios
/// clientes juntos) tendem a re-tentar em uníssono.
const READ_ERROR_BACKOFF_BASE: Duration = Duration::from_millis(400);
const READ_ERROR_BACKOFF_CAP: Duration = Duration::from_secs(5);

/// Alvos do buffer "estilo YouTube" (ver
/// `media_logic::buffer_gate::BufferTargets`) — valores aprovados para o
/// rollout inicial; ajustar depois com telemetria real de device (o CSV ja
/// expõe `video_q_depth`/`net_mbs`, ver `docs/DEBUGGING.md`).
const BUFFER_TARGETS: media_logic::buffer_gate::BufferTargets =
    media_logic::buffer_gate::BufferTargets {
        playing_local_sec: 2.0,
        playing_network_sec: 8.0,
        paused_target_sec: 25.0,
        resume_hysteresis: 0.8,
    };

// Teto de bytes do buffer profundo pausado: nao e mais uma constante fixa
// aqui — ver `media_logic::buffer_gate::paused_byte_ceiling_for_device`,
// chamada no ponto de uso (dentro de `load_at`) com `DEVICE_TOTAL_MEMORY_BYTES`,
// pra escalar pela RAM real do aparelho em vez de um numero cravado pro
// Quest 3. So se aplica pausado (tocando, os alvos em segundos do
// BUFFER_TARGETS acima já mantêm o consumo de memória pequeno o bastante
// pra não precisar de teto separado): em conteúdo 8K/360° (100-150Mbps), os
// 25s de `paused_target_sec` cheios passariam de 300-450MB sem este teto.

/// Envia `item` no canal com timeout, checando `is_running` entre
/// tentativas — evita bloquear para sempre se o consumidor parou de
/// drenar o canal (ex: durante shutdown) sem ter sido explicitamente
/// desconectado ainda. Retorna `false` se abortou (is_running virou
/// false, ou o receiver foi derrubado).
fn try_send_until_stopped<T>(
    sender: &crossbeam_channel::Sender<T>,
    mut item: T,
    is_running: &Mutex<bool>,
) -> bool {
    loop {
        match sender.send_timeout(item, std::time::Duration::from_millis(100)) {
            Ok(()) => return true,
            Err(crossbeam_channel::SendTimeoutError::Timeout(returned)) => {
                item = returned;
                if !*is_running.lock().unwrap() {
                    return false;
                }
            }
            Err(crossbeam_channel::SendTimeoutError::Disconnected(_)) => return false,
        }
    }
}

#[derive(Debug, PartialEq, Eq)]
enum PacketSend { Sent, Interrupted, Stopped }

// A full paused packet queue must not prevent the demuxer seeing a seek.
// The command remains queued for the demux loop; only the unsent packet is dropped.
fn send_packet_until_command<T, C>(
    sender: &crossbeam_channel::Sender<T>,
    mut item: T,
    is_running: &Mutex<bool>,
    commands: &crossbeam_channel::Receiver<C>,
) -> PacketSend {
    loop {
        if !*is_running.lock().unwrap() { return PacketSend::Stopped; }
        if !commands.is_empty() { return PacketSend::Interrupted; }
        match sender.send_timeout(item, Duration::from_millis(50)) {
            Ok(()) => return PacketSend::Sent,
            Err(crossbeam_channel::SendTimeoutError::Timeout(returned)) => item = returned,
            Err(crossbeam_channel::SendTimeoutError::Disconnected(_)) => return PacketSend::Stopped,
        }
    }
}

#[cfg(test)]
mod packet_send_tests {
    use super::*;
    use std::sync::mpsc;

    #[test]
    fn full_paused_queue_yields_to_seek_without_consuming_command() {
        let (packets, receiver) = crossbeam_channel::bounded(1);
        packets.send(1).unwrap();
        let (command_tx, command_rx) = crossbeam_channel::unbounded();
        let worker_commands = command_rx.clone();
        let (done_tx, done_rx) = mpsc::channel();
        let worker = std::thread::spawn(move || {
            let result = send_packet_until_command(&packets, 2, &Mutex::new(true), &worker_commands);
            done_tx.send(result).unwrap();
        });
        command_tx.send(42).unwrap();
        assert_eq!(done_rx.recv_timeout(Duration::from_secs(2)).unwrap(), PacketSend::Interrupted);
        assert_eq!(command_rx.try_recv().unwrap(), 42);
        assert_eq!(receiver.try_recv().unwrap(), 1);
        assert!(receiver.try_recv().is_err());
        worker.join().unwrap();
    }

    #[test]
    fn send_distinguishes_stop_disconnect_and_success() {
        let (packets, receiver) = crossbeam_channel::bounded(1);
        let (_, commands) = crossbeam_channel::unbounded::<()>();
        assert_eq!(send_packet_until_command(&packets, 1, &Mutex::new(true), &commands), PacketSend::Sent);
        assert_eq!(send_packet_until_command(&packets, 2, &Mutex::new(false), &commands), PacketSend::Stopped);
        drop(receiver);
        assert_eq!(send_packet_until_command(&packets, 3, &Mutex::new(true), &commands), PacketSend::Stopped);
    }
}

/// Fonte de aleatoriedade barata para o jitter do backoff (ver
/// `media_logic::retry_backoff::backoff_with_jitter`) — não precisa
/// qualidade criptográfica, só evitar que sessões diferentes se recuperando
/// do mesmo problema de rede retentem exatamente no mesmo instante. Evita
/// puxar a crate `rand`, que não existe em nenhum `Cargo.toml` do workspace
/// hoje.
fn cheap_rand_unit() -> f64 {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.subsec_nanos())
        .unwrap_or(0);
    (nanos % 1_000_000_000) as f64 / 1_000_000_000.0
}

/// Subtrai `amount` de `counter` sem estourar por baixo (satura em 0) —
/// usado pelos contadores de bytes enfileirados (`video_bytes_queued`/
/// `audio_bytes_queued`, ver buffer_gate em `load_at`). Um `fetch_sub` cru
/// faria wraparound silencioso pra perto de `u64::MAX` se o consumidor
/// descontasse mais do que o produtor somou (ex.: corrida entre reset de
/// sessão e uma última leitura em voo) — um teto de bytes lido como
/// "quase infinito" travaria o gate de buffer pra sempre.
fn saturating_sub_u64(counter: &AtomicU64, amount: u64) {
    let mut current = counter.load(Ordering::Relaxed);
    loop {
        let new = current.saturating_sub(amount);
        match counter.compare_exchange_weak(current, new, Ordering::Relaxed, Ordering::Relaxed) {
            Ok(_) => break,
            Err(actual) => current = actual,
        }
    }
}

enum DemuxCommand {
    SeekTo(f64, bool, u64, u64),
}

struct TaggedPacket {
    epoch: u64,
    packet: ffmpeg_next::Packet,
    /// True only when this exact compressed packet was accepted by the
    /// generation-bound live sender while local playback was still paused.
    queued_to_sender: bool,
}

/// Estado e threads de uma unica "geracao" de playback (um load_at()).
/// Cada load_at() cria uma sessao nova com suas proprias flags
/// is_running/is_playing, em vez de reaproveitar as flags da sessao
/// anterior. Isso evita o bug em que stop() seguido rapidamente de um
/// novo load_at() (como em seek()) reativa a mesma flag antes das
/// threads antigas notarem que deveriam parar, fazendo com que threads
/// de gerações diferentes fiquem escrevendo ao mesmo tempo na mesma
/// textura/saida de audio compartilhadas.
struct PlaybackSession {
    // Flags is_playing/is_running independentes desta geracao — ver
    // `media_logic::session::Generation` para o contrato testado
    // (rust/media-logic/src/session.rs) que este struct agora usa em vez de
    // reimplementar a mesma bookkeeping na mao.
    generation: media_logic::session::Generation,
    demux_thread: Option<thread::JoinHandle<()>>,
    video_thread: Option<thread::JoinHandle<()>>,
    audio_thread: Option<thread::JoinHandle<()>>,
    command_tx: crossbeam_channel::Sender<DemuxCommand>,
    lab_attach_tx: crossbeam_channel::Sender<(String, u64, Arc<std::sync::atomic::AtomicU8>, std::sync::mpsc::SyncSender<bool>)>,
    epoch: Arc<AtomicU64>,
    sync_seek_target: Arc<Mutex<Option<(u64, f64, u64)>>>,
    scheduled_start: Arc<ScheduledPlaybackRelease>,
}

impl PlaybackSession {
    fn is_playing(&self) -> bool {
        self.generation.is_playing()
    }

    fn set_playing(&self, playing: bool) {
        self.generation.set_playing(playing);
    }

    /// Sinaliza todas as threads da sessao para pararem e espera
    /// (join) elas de fato terminarem antes de retornar. Isso
    /// substitui o antigo `sleep(150ms)` "no chute" por uma garantia
    /// real de que nenhuma thread da geracao antiga segue viva.
    fn stop_and_join(mut self) {
        self.scheduled_start.cancel(None);
        let handles: Vec<_> = [
            self.demux_thread.take(),
            self.video_thread.take(),
            self.audio_thread.take(),
        ]
        .into_iter()
        .flatten()
        .collect();

        // Generation::stop_and_join sinaliza is_running=false, is_playing=true
        // (acorda threads paradas no sleep(50ms) do ramo "pausado") e so
        // entao faz join() de cada handle.
        self.generation.stop_and_join(handles);
    }
}

pub struct PlaybackController {
    texture_output: Arc<Mutex<TextureOutput>>,
    audio_output: Arc<Mutex<Option<AudioOutput>>>,
    sync_manager: Arc<SyncManager>,
    session: Option<PlaybackSession>,
    current_path: Option<String>,
    local_audio: bool,
    duration: f64,
    movie_fps: f32,
    // Persistido entre load_at() (o AudioOutput e recriado a cada troca de
    // video, mas o volume escolhido pelo usuario deve sobreviver a isso).
    volume: f32,
    // f32 (bits) compartilhado com o SyncManager e com a thread de audio
    // da sessao atual, para poder mudar a velocidade em tempo real sem
    // precisar recriar a sessao inteira.
    speed_bits: Arc<AtomicU32>,
    // Posicao ordinal da trilha de audio desejada (0 = primeira). Aplicada
    // no proximo load_at() — trocar de trilha ainda exige um reload, como
    // seek() ja faz.
    desired_audio_track: usize,
    audio_track_count: usize,
    current_audio_stream_index: Option<usize>,
    detected_screen_mode: u32,
    // T-HDR: transfer characteristic (EOTF) do stream de video atual,
    // detectada uma vez em load_at() a partir do que o FFmpeg reporta (ver
    // media_logic::color) — exposta pro C++ (bridge) escolher o pipeline
    // Vulkan certo (BT.709/SDR vs. BT.2020+tonemap pra PQ/HLG). SDR e o
    // default seguro antes do primeiro load_at() ou se o container nao
    // informa nada (mesma suposicao implicita que o pipeline sempre teve).
    hdr_transfer: media_logic::color::TransferFunction,
    auto_paused: bool,
    // Instrumentacao (docs/DEBUGGING.md), capturada em load_at() antes de
    // mover o Demuxer/HwDecoder pra dentro das threads de sessao — ver
    // getters no fim do impl. `None`/valores zerados antes do primeiro load.
    network_stats: Option<Arc<protocols::prefetch::PrefetchStats>>,
    video_queue: Option<crossbeam_channel::Sender<TaggedPacket>>,
    // F4: audio_tx sempre existiu (ver
    // load_at), mas so video_queue guardava o clone pra observabilidade — a fila de audio
    // era invisivel de fora, sem jeito de saber se o gargalo era decode/consumo de audio.
    audio_queue: Option<crossbeam_channel::Sender<TaggedPacket>>,
    frames_output: Option<Arc<std::sync::atomic::AtomicU64>>,
    frames_dropped: Option<Arc<std::sync::atomic::AtomicU64>>,
    // F4: decode_packet() descartava o Result inteiro (`let _ = ...`) — sem isto, um erro de
    // decode persistente era indistinguivel de "sem erro nenhum" na telemetria. Mesmo padrao
    // de frames_output/frames_dropped acima: vem de HwDecoder::metrics(), reatribuido a cada
    // load_at() (contador por sessao, nao cumulativo entre arquivos).
    decode_errors: Option<Arc<std::sync::atomic::AtomicU64>>,
    // F4: pacote corrompido/invalido descartado silenciosamente pelo demuxer (ver demuxer.rs).
    // Mesmo padrao de network_stats acima: vem de Demuxer::corrupt_packets, por sessao.
    demux_corrupt_packets: Option<Arc<std::sync::atomic::AtomicU64>>,
    // Conexao de rede reaproveitavel entre seeks no mesmo path (so SFTP por
    // enquanto) — ver `crate::demuxer::ConnectionCache`.
    connection_cache: crate::demuxer::ConnectionCache,
    seek_started_at: Arc<Mutex<Option<Instant>>>,
    seek_landing: Arc<Mutex<media_logic::seek_landing::SeekLanding>>,
    seek_latency_ms: Arc<AtomicU32>,
    // F4: fases do load_at() — antes so
    // logadas (log_info!), agora tambem consultaveis sem grep no logcat. Mesmo padrao de
    // seek_latency_ms acima: sobrevivem a troca de sessao, sobrescritas a cada load_at().
    load_phase_demux_open_ms: Arc<AtomicU32>,
    load_phase_decoder_ready_ms: Arc<AtomicU32>,
    load_phase_audio_ready_ms: Arc<AtomicU32>,
    av_drift_ms: Arc<AtomicI32>,
    // "Buffer estilo YouTube" (ver rust/media-logic/src/buffer_gate.rs): DTS
    // (bits de f64, convertido em segundos) do ultimo pacote de video que a
    // thread de demux enfileirou com sucesso, publicado a cada pacote — DTS
    // e nao PTS de proposito, porque pacotes saem do demuxer em ORDEM DE
    // DECODE e com B-frames o PTS nao e monotonico nessa ordem (ver
    // comentario no ponto de escrita, dentro de load_at). Usado tanto pelo
    // proprio gate (calcular buffered_sec) quanto pelo getter exposto na
    // bridge (get_buffered_ahead_sec). Resetado em load_at()/seek()/EOF/
    // erro pra posicao de destino, senao um valor de sessao/epoca anterior
    // faria o gate achar (por um instante) que ja ha buffer de sobra e
    // travar a leitura logo apos abrir/buscar/perder-e-retomar.
    last_enqueued_video_dts_bits: Arc<AtomicU64>,
    // Bytes fisicamente enfileirados (pacotes comprimidos, pre-decode) nos
    // canais video_tx/audio_tx agora — teto independente do alvo em
    // segundos do buffer_gate (ver paused_byte_ceiling_for_device, escalado
    // por DEVICE_TOTAL_MEMORY_BYTES), pra nao estourar memoria em conteudo
    // 8K/360 mesmo bufferizando bem a frente pausado.
    video_bytes_queued: Arc<AtomicU64>,
    audio_bytes_queued: Arc<AtomicU64>,
    // T-decode-present-split: quantos frames o MediaCodec ja decodificou
    // mas a video_thread ainda nao liberou/mostrou (fila `pending` local
    // ao loop, ver comentario la) — publicado a cada volta do loop, so
    // pra debug (docs/DEBUGGING.md). Pendurando perto do maximo do pool de
    // output buffers do hardware de forma sustentada = apresentacao nao
    // esta acompanhando o decode.
    video_present_pending: Arc<AtomicU32>,
    // Legendas (SRT / WebVTT / ASS / PGS — Fase 0.2/0.3)
    subtitle_entries: Option<Vec<media_logic::subtitle::SubtitleEntry>>,
    ass_subtitle: Option<media_logic::subtitle_ass::AssSubtitle>,
    pgs_subtitles: Option<Vec<media_logic::subtitle_pgs::PgsSubtitle>>,
    selected_subtitle_track: i32,
    subtitle_offset_ms: i64,
    available_subtitle_tracks: Vec<crate::subtitle_loader::SubtitleTrackInfo>,
    // T7.6 — idioma do sistema (ex.: "pt-BR"), usado para auto-selecionar uma
    // faixa embutida quando o usuário não escolheu nenhuma.
    preferred_subtitle_language: Option<String>,
}

impl PlaybackController {
    pub fn movie_fps(&self) -> f32 {
        if self.session.is_some() { self.movie_fps } else { 0.0 }
    }
    /// Used by the opt-in sync bridge to avoid controlling a different source.
    pub fn is_current_source(&self, path: &str) -> bool {
        self.session.is_some() && self.current_path.as_deref() == Some(path)
    }

    /// Submit a sync seek without the potentially blocking stop/reload fallback.
    pub fn try_sync_seek(&self, position: f64) -> bool {
        let Some(session) = self.session.as_ref() else { return false; };
        session.scheduled_start.cancel(None);
        // Hold the marker lock through submission so a fast decoder cannot
        // consume the old marker before the new one is recorded.
        let Ok(mut marker) = self.seek_started_at.try_lock() else { return false; };
        let previous = *marker;
        *marker = Some(Instant::now());
        self.seek_landing.lock().unwrap().cancel();
        if session.command_tx.send(DemuxCommand::SeekTo(position, true, 0, 0)).is_err() {
            *marker = previous;
            return false;
        }
        true
    }
    pub fn submit_barrier_seek(&self, position: f64, id: u64) -> bool {
        let Some(session) = self.session.as_ref() else { return false; };
        session.scheduled_start.cancel(None);
        let running_handle = session.generation.is_running_handle();
        let running = running_handle.lock().unwrap();
        if !*running { return false; }
        let mut landing = self.seek_landing.lock().unwrap();
        let Some(serial) = landing.begin_unique(id, position) else { return false; };
        if session.command_tx.send(DemuxCommand::SeekTo(position, true, id, serial)).is_err() {
            landing.cancel();
            return false;
        }
        true
    }
    pub fn barrier_landing(&self, id: u64) -> Option<f64> {
        let running_handle = self.session.as_ref()?.generation.is_running_handle();
        let running = running_handle.lock().unwrap();
        if !*running { return None; }
        self.seek_landing.lock().unwrap().result(id)
    }
    pub fn barrier_landing_status(&self, id: u64) -> u32 {
        self.seek_landing.lock().map(|landing| landing.status(id)).unwrap_or(0)
    }
    /// Arm only the output belonging to the current paused, landed source.
    /// Return a non-sensitive category so a failed opt-in route can be
    /// diagnosed without weakening any of its safety gates.
    pub fn arm_live_route_mute(&self, path: &str, request: u64, epoch: u64, session_id: &str, source: &str) -> i32 {
        let Some(session) = self.session.as_ref() else { return 2; };
        if !self.is_current_source(path) { return 3; }
        if session.is_playing() { return 4; }
        if self.barrier_landing(request).is_none() { return 5; }
        let generation = session.epoch.load(Ordering::SeqCst);
        let target = match session.sync_seek_target.lock() {
            Ok(target) => *target,
            Err(_) => return 6,
        };
        let Some((target_generation, _, target_request)) = target else { return 7; };
        if target_generation != generation { return 8; }
        if target_request != request { return 9; }
        audio::route_mute::shared_route_mute()
            .prepare_current_output_status(epoch, session_id, source) as i32
    }
    /// Debug-only caller must hold the controller lock and supply a landed
    /// barrier ID for this exact paused source. The audio thread checks again.
    pub fn attach_lab_after_barrier(&self, path: &str, request: u64) -> bool {
        let Some(session) = self.session.as_ref() else {
            crate::log_info!("audio_lab: attach session_missing");
            return false;
        };
        if !self.is_current_source(path) || session.is_playing() || self.barrier_landing(request).is_none() {
            crate::log_info!("audio_lab: attach source/paused/landing rejected");
            return false;
        }
        if let Some(expected) = crate::encoded_audio_export::pending_post_seek_source_identity(path) {
            if self.current_audio_stream_index != Some(expected.stream_index as usize) {
                crate::log_info!("audio_lab: selected_stream_mismatch");
                return false;
            }
        }
        let epoch = session.epoch.load(Ordering::SeqCst);
        if !session.sync_seek_target.lock().ok().and_then(|target| *target)
            .map_or(false, |(generation, _, id)| generation == epoch && id == request) {
            crate::log_info!("audio_lab: attach epoch/request rejected");
            return false;
        }
        let Some(status) = crate::encoded_audio_export::status_handle() else {
            crate::log_info!("audio_lab: attach status_handle_missing");
            return false;
        };
        let (tx, rx) = std::sync::mpsc::sync_channel(1);
        if session.lab_attach_tx.try_send((path.to_owned(), epoch, status.clone(), tx)).is_err() {
            crate::log_info!("audio_lab: attach worker_queue_rejected");
            return false;
        }
        let attached = rx.recv_timeout(Duration::from_secs(2)).unwrap_or(false);
        crate::log_info!("audio_lab: attach worker result={attached}");
        if !attached { crate::encoded_audio_export::cancel_if_current(&status); }
        attached
    }
    pub fn new() -> Self {
        let speed_bits = Arc::new(AtomicU32::new(1.0f32.to_bits()));
        Self {
            texture_output: Arc::new(Mutex::new(TextureOutput::new())),
            audio_output: Arc::new(Mutex::new(None)),
            sync_manager: Arc::new(SyncManager::new(speed_bits.clone(), 0.0)),
            session: None,
            current_path: None,
            local_audio: true,
            duration: 0.0,
            movie_fps: 0.0,
            volume: 1.0,
            speed_bits,
            desired_audio_track: 0,
            audio_track_count: 0,
            current_audio_stream_index: None,
            detected_screen_mode: 0,
            hdr_transfer: media_logic::color::TransferFunction::Sdr,
            auto_paused: false,
            network_stats: None,
            video_queue: None,
            audio_queue: None,
            frames_output: None,
            frames_dropped: None,
            decode_errors: None,
            demux_corrupt_packets: None,
            connection_cache: crate::demuxer::ConnectionCache::default(),
            seek_started_at: Arc::new(Mutex::new(None)),
            seek_landing: Arc::new(Mutex::new(media_logic::seek_landing::SeekLanding::default())),
            seek_latency_ms: Arc::new(AtomicU32::new(0)),
            load_phase_demux_open_ms: Arc::new(AtomicU32::new(0)),
            load_phase_decoder_ready_ms: Arc::new(AtomicU32::new(0)),
            load_phase_audio_ready_ms: Arc::new(AtomicU32::new(0)),
            av_drift_ms: Arc::new(AtomicI32::new(0)),
            last_enqueued_video_dts_bits: Arc::new(AtomicU64::new(0.0f64.to_bits())),
            video_bytes_queued: Arc::new(AtomicU64::new(0)),
            audio_bytes_queued: Arc::new(AtomicU64::new(0)),
            video_present_pending: Arc::new(AtomicU32::new(0)),
            subtitle_entries: None,
            ass_subtitle: None,
            pgs_subtitles: None,
            selected_subtitle_track: -1,
            subtitle_offset_ms: 0,
            available_subtitle_tracks: Vec::new(),
            preferred_subtitle_language: None,
        }
    }

    /// Erro retornado (se houver) precisa ser reportado pelo chamador via
    /// `set_last_playback_error` (ver `bridge::seek_video_playback`) — sem
    /// isso, uma falha aqui era inteiramente silenciosa: antes do frame
    /// congelado (T-seek-ux) isso pelo menos aparecia como tela preta
    /// obviamente quebrada; agora fica esperando atras do ultimo frame,
    /// parecendo "travado" em vez de "erro", se ninguem repassar o erro.
    pub fn seek(&mut self, position_sec: f64) -> Result<(), String> {
        let Some(path) = self.current_path.clone() else {
            return Ok(());
        };

        *self.seek_started_at.lock().unwrap() = Some(Instant::now());

        self.seek_landing.lock().unwrap().cancel();
        if let Some(session) = &self.session {
            if session
                .command_tx
                .send(DemuxCommand::SeekTo(position_sec, false, 0, 0))
                .is_ok()
            {
                return Ok(());
            }
        }

        let was_playing = self.is_playing();
        self.stop();
        self.load_with_audio_policy(&path, position_sec, was_playing, !was_playing, self.local_audio)
            .map_err(|e| e.to_string())?;
        if !was_playing {
            self.pause();
        }
        Ok(())
    }

    pub fn load(&mut self, path: &str) -> Result<(), Box<dyn std::error::Error>> {
        self.load_at(path, 0.0)
    }

    pub fn load_at(
        &mut self,
        path: &str,
        start_time: f64,
    ) -> Result<(), Box<dyn std::error::Error>> {
        self.load_at_with_initial_playing(path, start_time, true)
    }

    pub fn load_at_with_initial_playing(
        &mut self,
        path: &str,
        start_time: f64,
        initial_playing: bool,
    ) -> Result<(), Box<dyn std::error::Error>> {
        self.load_with_preview(path, start_time, initial_playing, false)
    }

    /// Preview is restricted to paused opens and is not a seek landing.
    pub fn load_with_preview(
        &mut self,
        path: &str,
        start_time: f64,
        initial_playing: bool,
        preview: bool,
    ) -> Result<(), Box<dyn std::error::Error>> {
        self.load_with_audio_policy(path, start_time, initial_playing, preview, true)
    }

    pub fn load_with_audio_policy(
        &mut self, path: &str, start_time: f64, initial_playing: bool, preview: bool, local_audio: bool,
    ) -> Result<(), Box<dyn std::error::Error>> {
        let load_started_at = Instant::now();
        // Consume at the load boundary, including failed opens and seeks; the
        // credential must never drift into a later unrelated playback session.
        {
            let mut marker = self.seek_started_at.lock().unwrap();
            if marker.is_none() {
                *marker = Some(load_started_at);
            }
        }

        // Garante que a geracao anterior (se houver) esta totalmente
        // parada antes de tocar em qualquer estado compartilhado.
        if let Some(session) = self.session.take() {
            session.stop_and_join();
        }
        let export_options = crate::encoded_audio_export::take_options(path);
        let export_options = if local_audio { export_options } else { None };

        self.movie_fps = 0.0;

        self.current_path = Some(path.to_string());
        self.local_audio = local_audio;
        let mut demuxer =
            Demuxer::open(path, Some(&mut self.connection_cache)).map_err(|e| e.to_string())?;
        crate::log_info!(
            "load_at: demux_open={}ms",
            load_started_at.elapsed().as_millis()
        );
        self.load_phase_demux_open_ms.store(
            load_started_at
                .elapsed()
                .as_millis()
                .min(u128::from(u32::MAX)) as u32,
            Ordering::Relaxed,
        );
        self.network_stats = demuxer.network_stats.clone();
        self.demux_corrupt_packets = Some(demuxer.corrupt_packets.clone());
        demuxer.select_audio_track(self.desired_audio_track);
        self.current_audio_stream_index = demuxer.audio_stream_index;
        self.audio_track_count = demuxer.audio_streams.len();
        self.duration = demuxer.input_context.duration() as f64 / 1_000_000.0;

        let video_idx = demuxer.video_stream_index.ok_or("No video stream")?;
        let mut width = 1920;
        let mut height = 1080;
        let mut codec_id = ffmpeg_next::codec::Id::None;
        let mut video_fps = 0.0f32;
        let mut transfer_function = media_logic::color::TransferFunction::Sdr;
        let mut avcol_spc = 2; // AVCOL_SPC_UNSPECIFIED
        let mut avcol_range = 0; // AVCOL_RANGE_UNSPECIFIED
        if let Some(stream) = demuxer.input_context.stream(video_idx) {
            codec_id = stream.parameters().id();
            let (r_val, avg_val) = unsafe {
                let r_fps = (*stream.as_ptr()).r_frame_rate;
                let avg_fps = (*stream.as_ptr()).avg_frame_rate;
                let r = if r_fps.den > 0 { r_fps.num as f32 / r_fps.den as f32 } else { 0.0 };
                let a = if avg_fps.den > 0 { avg_fps.num as f32 / avg_fps.den as f32 } else { 0.0 };
                (r, a)
            };
            // Prefer container r_frame_rate when avg_frame_rate is slightly skewed by
            // interpolation/VFR timestamps (e.g. 72/1 vs 72.32 avg on Topaz MP4s).
            video_fps = if r_val.is_finite() && (1.0..=240.0).contains(&r_val)
                && (avg_val <= 0.0 || (avg_val - r_val).abs() <= 1.0)
            {
                r_val
            } else if avg_val.is_finite() && (1.0..=240.0).contains(&avg_val) {
                avg_val
            } else {
                r_val
            };
            if let Ok(decoder) =
                ffmpeg_next::codec::context::Context::from_parameters(stream.parameters())
            {
                if let Ok(video_decoder_ctx) = decoder.decoder().video() {
                    width = video_decoder_ctx.width() as u32;
                    height = video_decoder_ctx.height() as u32;
                    // T-HDR: le a transfer characteristic (EOTF) que o
                    // container/codec declarou pra este stream — ver
                    // media_logic::color pro porque do numero cru em vez
                    // do tipo do ffmpeg-next (media-logic nao depende dele).
                    let trc: ffmpeg_next::ffi::AVColorTransferCharacteristic =
                        video_decoder_ctx.color_transfer_characteristic().into();
                    transfer_function = media_logic::color::from_avcol_trc(trc as i32);
                    let spc: ffmpeg_next::ffi::AVColorSpace =
                        video_decoder_ctx.color_space().into();
                    avcol_spc = spc as i32;
                    let range: ffmpeg_next::ffi::AVColorRange =
                        video_decoder_ctx.color_range().into();
                    avcol_range = range as i32;
                }
            }
        }
        self.hdr_transfer = transfer_function;

        let (fmt3d, _) = crate::format3d_detect::detect(&demuxer, path, width, height);
        self.detected_screen_mode = fmt3d.to_screen_mode_index();

        // Descoberta de legendas sidecar (.srt/.vtt) e trilhas embutidas (T9.1, T9.6)
        self.available_subtitle_tracks = crate::subtitle_loader::probe_sidecar_subtitles(path);
        for (i, &stream_idx) in demuxer.subtitle_streams.iter().enumerate() {
            let (lang, title) = if let Some(stream) = demuxer.input_context.stream(stream_idx) {
                let meta = stream.metadata();
                (
                    meta.get("language").unwrap_or_default().to_string(),
                    meta.get("title").unwrap_or_default().to_string(),
                )
            } else {
                (String::new(), String::new())
            };
            self.available_subtitle_tracks
                .push(crate::subtitle_loader::SubtitleTrackInfo {
                    title: if title.is_empty() {
                        format!("Track {}", i + 1)
                    } else {
                        title
                    },
                    language: lang,
                    is_external: false,
                    source_path: None,
                    stream_index: Some(stream_idx),
                });
        }
        if self.selected_subtitle_track >= 0
            && (self.selected_subtitle_track as usize) < self.available_subtitle_tracks.len()
        {
            self.load_subtitle_track(self.selected_subtitle_track as usize);
        } else if self.selected_subtitle_track < 0 && !self.available_subtitle_tracks.is_empty() {
            // T7.6 — nenhuma faixa escolhida pelo usuário: auto-selecionar pela
            // correspondência com o idioma do sistema, se houver.
            if let Some(lang) = &self.preferred_subtitle_language {
                let langs: Vec<String> = self
                    .available_subtitle_tracks
                    .iter()
                    .map(|t| t.language.clone())
                    .collect();
                if let Some(idx) =
                    media_logic::subtitle::match_subtitle_language(&langs, lang.as_str())
                {
                    self.selected_subtitle_track = idx as i32;
                    self.load_subtitle_track(idx);
                }
            }
        }

        // O Quest 3 (MediaCodec) exige o mime correto do decoder de hardware;
        // usar "video/avc" para um stream HEVC falha ou decodifica lixo.
        // VP9/AV1 nao usam framing NAL (avcC/hvcC) — os pacotes ja vem no
        // formato bruto que o MediaCodec espera, converter pra Annex-B
        // corromperia os dados.
        let (mime, video_is_nal_based) = crate::decoder::mime_for_codec_id(codec_id)?;

        let mut tex = self.texture_output.lock().unwrap();
        // Allocate with exact size of the video
        tex.allocate(width, height).map_err(|e| e.to_string())?;
        let window = tex.get_window();
        drop(tex);

        if start_time > 0.0 {
            let target_ts = (start_time * 1000000.0) as i64;
            let _ = demuxer.input_context.seek(target_ts, ..);
        }

        let mut format = MediaFormat::new();
        format.set_str("mime", mime);
        format.set_i32("width", width as i32);
        format.set_i32("height", height as i32);

        // F3 (T1.1): max-input-size dimensionado para 8K/4K para evitar estouro de buffer de entrada
        let max_dim = width.max(height);
        let max_input_size = if max_dim >= 7000 {
            4 * 1024 * 1024 // 4 MB para 8K
        } else if max_dim >= 3800 {
            2 * 1024 * 1024 // 2 MB para 4K
        } else {
            1024 * 1024 // 1 MB para 1080p
        };
        format.set_i32("max-input-size", max_input_size);
        // Prioridade de decodificação realtime (0 = realtime / baixa latência)
        format.set_i32("priority", 0);

        // Repassa ao MediaCodec o espaco de cor declarado pelo container: o
        // dataspace do buffer decodificado vira o `suggestedYcbcrModel/Range`
        // que o caminho Vulkan usa pra criar a conversao YCbCr
        // (GetOrImportVideoFrame). Valores de android.media.MediaFormat:
        // COLOR_TRANSFER_SDR_VIDEO=3, COLOR_TRANSFER_ST2084=6, COLOR_TRANSFER_HLG=7.
        format.set_i32(
            "color-standard",
            media_logic::color::media_format_color_standard(transfer_function, avcol_spc, height),
        );
        if let Some(range) = media_logic::color::media_format_color_range(avcol_range) {
            format.set_i32("color-range", range);
        }
        match transfer_function {
            media_logic::color::TransferFunction::Sdr => format.set_i32("color-transfer", 3),
            media_logic::color::TransferFunction::Pq => format.set_i32("color-transfer", 6),
            media_logic::color::TransferFunction::Hlg => format.set_i32("color-transfer", 7),
        }

        if max_dim >= 7000 && video_fps > 30.0 {
            crate::log_warn!(
                "Aviso de capacidade 8K: Conteúdo {}x{} a {:.1} fps detectado. Hardware móvel XR2 opera no limite de throughput de decode.",
                width, height, video_fps
            );
        }

        let video_decoder = HwDecoder::new_configured_and_started(mime, &format, window.as_ref())
            .map_err(|e| e.to_string())?;
        let (frames_output, frames_dropped, decode_errors) = video_decoder.metrics();
        self.frames_output = Some(frames_output);
        self.frames_dropped = Some(frames_dropped);
        self.decode_errors = Some(decode_errors);
        crate::log_info!(
            "load_at: decoder_ready={}ms",
            load_started_at.elapsed().as_millis()
        );
        self.load_phase_decoder_ready_ms.store(
            load_started_at
                .elapsed()
                .as_millis()
                .min(u128::from(u32::MAX)) as u32,
            Ordering::Relaxed,
        );

        let mut sps_pps = None;
        if let Some(ed) = demuxer.get_video_extradata() {
            sps_pps = match codec_id {
                ffmpeg_next::codec::Id::HEVC => crate::hevc::extract_vps_sps_pps(&ed),
                ffmpeg_next::codec::Id::H264 => crate::h264::extract_sps_pps(&ed),
                ffmpeg_next::codec::Id::AV1 => crate::av1::extract_config_obus(&ed),
                // VP9 nao tem SPS/PPS/config OBU em banda: cada keyframe ja
                // carrega dimensao/perfil no proprio bitstream.
                _ => None,
            };
        }

        if !local_audio {
            demuxer.audio_stream_index = None;
        }
        let mut audio_decoder = demuxer
            .audio_stream_index
            .and_then(|idx| AudioDecoder::new(&demuxer.input_context, idx).ok());
        let audio_stream_present = demuxer.audio_stream_index.is_some();

        let mut audio_out = None;
        if local_audio && audio_decoder.is_some() {
            if let Ok(mut out) = AudioOutput::new() {
                if initial_playing {
                    let _ = out.start();
                }
                audio_out = Some(out);
            }
        }
        if export_options.is_some() {
            crate::log_info!("audio_lab: decoder={} output={} initial_playing={}",
                audio_decoder.is_some(), audio_out.is_some(), initial_playing);
        }
        crate::log_info!(
            "load_at: audio_ready={}ms",
            load_started_at.elapsed().as_millis()
        );
        self.load_phase_audio_ready_ms.store(
            load_started_at
                .elapsed()
                .as_millis()
                .min(u128::from(u32::MAX)) as u32,
            Ordering::Relaxed,
        );

        if let Ok(mut out_guard) = self.audio_output.lock() {
            // Reaplica o volume persistido (o AudioOutput e recriado a cada load).
            if let Some(out) = &audio_out {
                out.set_volume(self.volume);
            }
            *out_guard = audio_out;
        }

        let mut video_time_base = 0.0;
        if let Some(stream) = demuxer.input_context.stream(video_idx) {
            let tb = stream.time_base();
            video_time_base = f64::from(tb);
        }

        let mut audio_time_base = 0.0;
        // Only AC-3 48 kHz six-channel streams are eligible for the narrow
        // experimental receiver protocol. Receiver validates each bitstream.
        let mut export_time_base = None;
        if let Some(a_idx) = demuxer.audio_stream_index {
            if let Some(stream) = demuxer.input_context.stream(a_idx) {
                let tb = stream.time_base();
                audio_time_base = f64::from(tb);
                let params = stream.parameters();
                let supported = unsafe {
                    let p = params.as_ptr();
                    !p.is_null() && (*p).sample_rate == 48000 && (*p).ch_layout.nb_channels == 6
                        && (*p).extradata_size == 0
                };
                if supported && params.id() == ffmpeg_next::codec::Id::AC3
                    && tb.numerator() > 0 && tb.denominator() > 0 {
                    export_time_base = Some((tb.numerator(), tb.denominator()));
                }
            }
        }

        let texture_output_clone = self.texture_output.clone();
        let audio_output_clone = self.audio_output.clone();

        // Sempre parte de um SyncManager limpo por geracao: mais simples
        // e mais previsivel do que tentar "resetar" o anterior.
        // start() precisa de &mut, entao e chamado antes de mover o
        // SyncManager para dentro do Arc (compartilhado com as threads).
        let mut sync_manager = SyncManager::new(self.speed_bits.clone(), start_time);
        sync_manager.start();
        if !initial_playing {
            sync_manager.pause();
        }
        let sync_manager = Arc::new(sync_manager);
        self.sync_manager = sync_manager.clone();
        if start_time > 0.0 {
            self.sync_manager.update_master_clock(start_time);
        }
        // Reseta o estado do buffer_gate para o novo ponto de partida —
        // sem isso, um PTS/contador de bytes deixado pela sessao anterior
        // faria o gate (calculado a partir de last_enqueued_video_dts_bits)
        // achar que ja ha buffer de sobra e travar a demux logo na abertura.
        self.last_enqueued_video_dts_bits
            .store(start_time.to_bits(), Ordering::Relaxed);
        self.video_bytes_queued.store(0, Ordering::Relaxed);
        self.audio_bytes_queued.store(0, Ordering::Relaxed);

        // Backstop de seguranca, nao mais o mecanismo principal de controle de
        // buffer (isso agora e o buffer_gate por duracao/bytes, ver abaixo) —
        // so evita que um bug no gate consuma memoria sem limite. Dimensionado
        // generosamente (~5s a 60fps) pra nao ser o fator limitante antes do
        // teto de bytes (paused_byte_ceiling_for_device) entrar em acao.
        let (video_tx, video_rx) = crossbeam_channel::bounded::<TaggedPacket>(300);
        let (audio_tx, audio_rx) = crossbeam_channel::bounded::<TaggedPacket>(300);
        // The demuxer can discard pre-seek backlog even while both consumers are paused.
        let video_rx_d = video_rx.clone();
        let audio_rx_d = audio_rx.clone();
        // Clone do Sender so pra poder consultar profundidade (`len()`) de
        // fora da thread de demux — nao envia nada por este handle, ver
        // get_video_queue_depth().
        self.video_queue = Some(video_tx.clone());
        // F4: mesmo motivo do video_queue acima — a fila de audio era invisivel de fora
        // antes disto, ver get_audio_queue_depth().
        self.audio_queue = Some(audio_tx.clone());

        let (command_tx, command_rx) = crossbeam_channel::unbounded::<DemuxCommand>();

        // Epoca da sessao — so a thread de demux escreve (dentro do tratamento
        // de DemuxCommand::SeekTo); video/audio usam pra descartar pacotes de
        // uma epoca ja superada e pra saber quando rearmar o pre-roll (ver TaggedPacket).
        let epoch: Arc<AtomicU64> = Arc::new(AtomicU64::new(0));
        let epoch_d = epoch.clone();
        let epoch_v = epoch.clone();
        let epoch_a = epoch.clone();
        // Shared-audio can attach after a paused seek, so its activation is too
        // late to capture the landing. Limit this to the debug diagnostics
        // writer, but include all playback sessions while that writer is active.
        let anchor_trace = if media_logic::sync_diagnostics::enabled() {
            Some((media_logic::sync_diagnostics::next_anchor_generation(), Arc::new(media_logic::sync_diagnostics::AnchorBudget::new())))
        } else { None };
        let anchor_trace_v = anchor_trace.clone();
        let anchor_trace_d = anchor_trace.clone();
        let anchor_trace_a = anchor_trace;
        let (lab_attach_tx, lab_attach_rx) = crossbeam_channel::bounded::<(String, u64, Arc<std::sync::atomic::AtomicU8>, std::sync::mpsc::SyncSender<bool>)>(1);
        // Publish the target together with its epoch before exposing that epoch.
        // Non-sync seeks and recovery epochs deliberately retain old behavior.
        self.seek_landing.lock().unwrap().cancel();
        let landing_result_v = self.seek_landing.clone();
        let landing_result_a = self.seek_landing.clone();
        let landing_result_d = self.seek_landing.clone();
        let sync_seek_target = Arc::new(Mutex::new(None::<(u64, f64, u64)>));
        let sync_seek_target_d = sync_seek_target.clone();
        let sync_seek_target_v = sync_seek_target.clone();
        let sync_seek_target_a = sync_seek_target.clone();

        let seek_started_at_v = self.seek_started_at.clone();
        let seek_latency_v = self.seek_latency_ms.clone();
        let av_drift_v = self.av_drift_ms.clone();
        let last_enqueued_video_dts_bits_d = self.last_enqueued_video_dts_bits.clone();
        let video_bytes_queued_d = self.video_bytes_queued.clone();
        let video_bytes_queued_v = self.video_bytes_queued.clone();
        let audio_bytes_queued_d = self.audio_bytes_queued.clone();
        let audio_bytes_queued_a = self.audio_bytes_queued.clone();

        // Flags desta geracao: nao sao compartilhadas com nenhuma
        // sessao anterior ou futura (ver media_logic::session::Generation e
        // seus testes em rust/media-logic/src/session.rs).
        let generation = media_logic::session::Generation::with_initial_playing(initial_playing);
        let is_playing = generation.is_playing_handle();
        let is_running = generation.is_running_handle();

        let is_playing_v = is_playing.clone();
        let is_playing_a = is_playing.clone();
        let is_playing_d = is_playing.clone();

        let is_running_v = is_running.clone();
        let is_running_a = is_running.clone();
        let is_running_d = is_running.clone();

        // Thread 1: Demuxer
        let sync_d = sync_manager.clone();
        let demux_thread = thread::spawn(move || {
            DEMUX_THREAD_TID.store(unsafe { libc::gettid() }, Ordering::Relaxed);
            // Ultima posicao de video (em segundos) que efetivamente saiu do
            // demuxer com sucesso — alvo da retomada apos erro de leitura
            // (ver READ_ERROR_MAX_RESUME_ATTEMPTS). Comeca em start_time
            // porque e de la que esta sessao de fato partiu.
            let mut last_good_pos_sec: f64 = start_time.max(0.0);
            let mut consecutive_read_errors: u32 = 0;
            // Fonte de rede (PrefetchReader por tras) vs. local/http:// puro —
            // decide qual alvo do BUFFER_TARGETS o gate usa (ver
            // media_logic::buffer_gate::BufferTargets).
            let is_network_source = demuxer.network_stats.is_some();
            let mut buffer_gate_state = media_logic::buffer_gate::GateState::Read;
            let mut barrier_preroll = false;
            let mut barrier_eof = false;
            let mut barrier_seal_pending = false;
            let mut prefix = media_logic::seek_landing::AudioPrefix::new(4096, 32 * 1024 * 1024);
            let mut pending_video: Option<TaggedPacket> = None;
            let mut sealed = false;
            let mut skip_ledger = media_logic::sync_diagnostics::PacketLedger::default();
            let mut skip_epoch = 0;
            let mut skip_invalid = false;
            let report_skips = |epoch, ledger, final_snapshot, invalid, reason| {
                if let Some((generation, _)) = &anchor_trace_d {
                    media_logic::sync_diagnostics::record(media_logic::sync_diagnostics::Event::PacketDiscard {
                        generation: *generation, epoch, kind: 1, final_snapshot, invalid, reason, time_base: audio_time_base, ledger,
                    });
                }
            };
            loop {
                if !*is_running_d.lock().unwrap() {
                    break;
                }

                if let Ok(DemuxCommand::SeekTo(target_sec, exact_sync, request_id, serial)) = command_rx.try_recv() {
                    prefix.clear();
                    pending_video = None;
                    sealed = false;
                    barrier_eof = false;
                    barrier_seal_pending = request_id != 0;
                    if barrier_preroll { report_skips(skip_epoch, skip_ledger, true, skip_invalid, 0); }
                    skip_ledger = Default::default();
                    skip_invalid = false;
                    // Publish a new epoch before discarding queued old packets; consumers
                    // also reject any old packet they raced us to receive.
                    let next_epoch = epoch_d.load(Ordering::SeqCst) + 1;
                    if request_id != 0 { landing_result_d.lock().unwrap().bind(serial, next_epoch); }
                    *sync_seek_target_d.lock().unwrap() = if exact_sync { Some((next_epoch, target_sec, request_id)) } else { None };
                    epoch_d.store(next_epoch, Ordering::SeqCst);
                    for tagged in video_rx_d.try_iter() {
                        saturating_sub_u64(&video_bytes_queued_d, tagged.packet.data().map(|d| d.len()).unwrap_or(0) as u64);
                    }
                    for tagged in audio_rx_d.try_iter() {
                        saturating_sub_u64(&audio_bytes_queued_d, tagged.packet.data().map(|d| d.len()).unwrap_or(0) as u64);
                    }
                    barrier_preroll = request_id != 0;
                    skip_epoch = next_epoch;
                    let target_ts = (target_sec * 1_000_000.0) as i64;
                    // Limite superior explícito (..target_ts) força o FFmpeg a encontrar
                    // uma keyframe <= target_ts (AVSEEK_FLAG_BACKWARD), evitando que seeks
                    // para trás saltem para frente. Se falhar, tenta range aberto como fallback.
                    let seek_ok = if let Err(e) = demuxer.input_context.seek(target_ts, ..target_ts) {
                        crate::log_warn!(
                            "Demuxer: seek delimitado para {:.2}s falhou ({e}), tentando range aberto",
                            target_sec
                        );
                        demuxer.input_context.seek(target_ts, ..).is_ok()
                    } else { true };
                    if !seek_ok {
                        // Never acknowledge a frame after both demux seek attempts failed.
                        *sync_seek_target_d.lock().unwrap() = None;
                        landing_result_d.lock().unwrap().cancel_epoch(next_epoch);
                        barrier_preroll = false;
                        barrier_seal_pending = false;
                        continue;
                    }
                    // Placeholder ate a thread de video/audio "pousar" e corrigir o
                    // clock pra posicao real (ver PrerollState::take_landing) — so
                    // evita a barra de progresso piscar um valor velho nesse meio-tempo.
                    sync_d.update_master_clock(target_sec);
                    // Seek deliberado do usuario: a posicao de retomada apos um
                    // eventual erro de leitura passa a ser aqui, nao onde a sessao
                    // estava antes, e o orcamento de tentativas "perto da posicao
                    // atual" recomeca do zero.
                    last_good_pos_sec = target_sec.max(0.0);
                    consecutive_read_errors = 0;
                    // Sem isto, buffered_seconds() compararia o PTS bufferizado
                    // ANTES do seek com a posicao nova — apos um seek pra tras,
                    // pareceria que ja ha buffer de sobra e o gate travaria a
                    // leitura bem na hora em que precisa de pacotes novos.
                    last_enqueued_video_dts_bits_d.store(target_sec.to_bits(), Ordering::Relaxed);
                    buffer_gate_state = media_logic::buffer_gate::GateState::Read;
                }

                let buffered_sec = media_logic::buffer_gate::buffered_seconds(
                    f64::from_bits(last_enqueued_video_dts_bits_d.load(Ordering::Relaxed)),
                    sync_d.get_master_clock(),
                );
                let bytes_queued = video_bytes_queued_d.load(Ordering::Relaxed)
                    + audio_bytes_queued_d.load(Ordering::Relaxed);
                let is_paused = !*is_playing_d.lock().unwrap();
                if !is_paused {
                    if barrier_preroll { report_skips(skip_epoch, skip_ledger, true, skip_invalid, 0); skip_ledger = Default::default(); }
                }
                // Prefix handoff may finish before the audio worker publishes its
                // reset. Keep the seal check alive independently of preroll state.
                if barrier_seal_pending && !sealed && !prefix.failed() {
                    let playing = !is_paused;
                    let mut landing = landing_result_d.lock().unwrap();
                    sealed = landing.update_for_play_state(skip_epoch, playing, sealed);
                    if sealed {
                        barrier_seal_pending = false;
                        crate::log_info!("joint_seek: sealed epoch={skip_epoch}");
                    } else if playing {
                        barrier_seal_pending = false;
                    }
                }
                if barrier_preroll {
                    if prefix.failed() {
                        media_logic::seek_landing::SeekLanding::terminate(&is_running_d, &landing_result_d);
                        break;
                    }
                    let allow_paused_live_export = is_paused
                        && crate::encoded_audio_export::paused_live_prebuffer_enabled();
                    if sealed && is_paused && !allow_paused_live_export {
                        thread::sleep(Duration::from_millis(5));
                        continue;
                    }
                    if !is_paused || allow_paused_live_export {
                        use media_logic::seek_landing::{HandoffSend, HandoffStep};
                        // Hold the play-state lock only across a nonblocking try_send,
                        // never across sleep, I/O or a channel wait.
                        let playing = is_playing_d.lock().unwrap();
                        let step = prefix.handoff(*playing, allow_paused_live_export, |tagged, bytes| {
                            audio_bytes_queued_d.fetch_add(bytes as u64, Ordering::Relaxed);
                            match audio_tx.try_send(tagged) {
                                Ok(()) => HandoffSend::Sent,
                                Err(crossbeam_channel::TrySendError::Full(item)) => {
                                    saturating_sub_u64(&audio_bytes_queued_d, bytes as u64);
                                    HandoffSend::Full(item)
                                }
                                Err(crossbeam_channel::TrySendError::Disconnected(item)) => {
                                    saturating_sub_u64(&audio_bytes_queued_d, bytes as u64);
                                    HandoffSend::Disconnected(item)
                                }
                            }
                        });
                        drop(playing);
                        match step {
                            HandoffStep::Empty => barrier_preroll = false,
                            HandoffStep::Sent => continue,
                            HandoffStep::Paused | HandoffStep::Full => {
                                thread::sleep(Duration::from_millis(2));
                                continue;
                            }
                            HandoffStep::Disconnected => {
                                media_logic::seek_landing::SeekLanding::terminate(&is_running_d, &landing_result_d);
                                break;
                            }
                        }
                    }
                }
                if let Some(tagged) = pending_video.take() {
                    let bytes = tagged.packet.data().map(|d| d.len()).unwrap_or(0) as u64;
                    video_bytes_queued_d.fetch_add(bytes, Ordering::Relaxed);
                    match video_tx.try_send(tagged) {
                        Ok(()) => {},
                        Err(crossbeam_channel::TrySendError::Full(item)) => {
                            saturating_sub_u64(&video_bytes_queued_d, bytes);
                            pending_video = Some(item);
                            thread::sleep(Duration::from_millis(2));
                            continue;
                        }
                        Err(crossbeam_channel::TrySendError::Disconnected(_)) => {
                            saturating_sub_u64(&video_bytes_queued_d, bytes);
                            media_logic::seek_landing::SeekLanding::terminate(&is_running_d, &landing_result_d);
                            break;
                        }
                    }
                }
                let byte_ceiling = if is_paused {
                    media_logic::buffer_gate::paused_byte_ceiling_for_device(
                        DEVICE_TOTAL_MEMORY_BYTES.load(Ordering::Relaxed),
                    )
                } else {
                    u64::MAX
                };
                buffer_gate_state = media_logic::buffer_gate::next_gate_state(
                    buffer_gate_state,
                    buffered_sec,
                    bytes_queued,
                    &BUFFER_TARGETS,
                    byte_ceiling,
                    is_paused,
                    is_network_source,
                );
                if !barrier_preroll && buffer_gate_state == media_logic::buffer_gate::GateState::Wait {
                    // Nao consome CPU/rede à toa: o PrefetchReader por tras do
                    // demuxer.read_packet() so avanca quando este chega a ser
                    // chamado, entao esperar aqui tambem pausa o read-ahead de
                    // rede de fato, nao so o empacotamento.
                    thread::sleep(std::time::Duration::from_millis(50));
                    continue;
                }
                if barrier_eof {
                    // Short clips (e.g. calibration clips) can reach EOF before
                    // a paused barrier seek finishes sealing or while buffered
                    // packets are still queued for playback. Wait here instead
                    // of spinning on EOF or bumping the playback epoch early.
                    let queued = video_bytes_queued_d.load(Ordering::Relaxed)
                        + audio_bytes_queued_d.load(Ordering::Relaxed);
                    if is_paused || barrier_preroll || queued > 0 {
                        thread::sleep(Duration::from_millis(5));
                        continue;
                    }
                }

                let current_epoch = epoch_d.load(Ordering::SeqCst);
                let Some(read) = media_logic::session::read_packet_for_epoch(
                    current_epoch,
                    || demuxer.read_packet(),
                    || epoch_d.load(Ordering::SeqCst),
                ) else {
                    // The demux read may block while a seek/load advances the
                    // playback epoch. Never enqueue that in-flight old packet
                    // under the newer epoch; the next loop observes fresh state.
                    continue;
                };
                match read {
                    crate::demuxer::ReadPacketOutcome::Packet(idx, packet) => {
                        consecutive_read_errors = 0;
                        let packet_len = packet.data().map(|d| d.len()).unwrap_or(0) as u64;
                        if idx == video_idx {
                            if let Some(pts) = packet.pts() {
                                last_good_pos_sec = (pts as f64 * video_time_base).max(0.0);
                            }
                            // DTS, nao PTS: pacotes saem do demuxer em ORDEM DE
                            // DECODE, e com B-frames o PTS de pacotes sucessivos
                            // NAO e monotonico nessa ordem (ex.: I,P,B,B em
                            // ordem de decode tem PTS fora de ordem — o P vem
                            // antes dos B na fila mas sua PTS e posterior). Usar
                            // PTS aqui fazia buffered_seconds() oscilar
                            // erraticamente (ora parecendo que ja ha buffer de
                            // sobra, ora que nao ha nada), o gate abrir/fechar
                            // sem previsibilidade, e o playback engasgar e
                            // "pular" tentando se recuperar (ver
                            // CATCH_UP_SKIP_THRESHOLD_SEC) — bug real observado
                            // em video com B-frames apos o rollout do buffer_gate.
                            // DTS e monotonico na mesma ordem em que os pacotes
                            // de fato atravessam a fila, entao mede
                            // corretamente "quanto ja foi demuxado a frente do
                            // consumo". Cai para PTS so se o container nao
                            // populou DTS (streams sem B-frames costumam ter
                            // DTS==PTS de qualquer forma).
                            if let Some(dts) = packet.dts().or_else(|| packet.pts()) {
                                let buffer_pos_sec = (dts as f64 * video_time_base).max(0.0);
                                last_enqueued_video_dts_bits_d
                                    .store(buffer_pos_sec.to_bits(), Ordering::Relaxed);
                            }
                            if barrier_preroll {
                                pending_video = Some(TaggedPacket { epoch: current_epoch, packet, queued_to_sender: false });
                                continue;
                            }
                            video_bytes_queued_d.fetch_add(packet_len, Ordering::Relaxed);
                            let result = send_packet_until_command(
                                &video_tx,
                                TaggedPacket {
                                    epoch: current_epoch,
                                    packet,
                                    queued_to_sender: false,
                                },
                                &is_running_d,
                                &command_rx,
                            );
                            if result != PacketSend::Sent {
                                saturating_sub_u64(&video_bytes_queued_d, packet_len);
                                if result == PacketSend::Stopped { break; }
                                continue;
                            }
                        } else if demuxer.audio_stream_index == Some(idx) {
                            // Retain the entire interleaved prefix without blocking video.
                            if barrier_preroll {
                                if !prefix.push(TaggedPacket { epoch: current_epoch, packet, queued_to_sender: false }, packet_len as usize) {
                                    crate::log_warn!("seek audio prefix overflow; readiness withheld");
                                    media_logic::seek_landing::SeekLanding::terminate(&is_running_d, &landing_result_d);
                                    break;
                                }
                                continue;
                            }
                            audio_bytes_queued_d.fetch_add(packet_len, Ordering::Relaxed);
                            let result = send_packet_until_command(
                                &audio_tx,
                                TaggedPacket {
                                    epoch: current_epoch,
                                    packet,
                                    queued_to_sender: false,
                                },
                                &is_running_d,
                                &command_rx,
                            );
                            if result != PacketSend::Sent {
                                saturating_sub_u64(&audio_bytes_queued_d, packet_len);
                                if result == PacketSend::Stopped { break; }
                                continue;
                            }
                        }
                    }
                    crate::demuxer::ReadPacketOutcome::Eof => {
                        if barrier_preroll {
                            // Short clips (e.g. a 6.5 s calibration clip) can
                            // reach EOF while buffering their complete prefix
                            // during a paused barrier seek. Keep the demux
                            // worker alive and wait for landing/seal/playback.
                            if !prefix.failed() {
                                crate::log_info!("joint_seek: eof_buffered epoch={current_epoch}");
                                barrier_eof = true;
                                thread::sleep(Duration::from_millis(5));
                                continue;
                            }
                            media_logic::seek_landing::SeekLanding::terminate(&is_running_d, &landing_result_d);
                            break;
                        }
                        if is_paused {
                            // Never loop to 0 or bump epoch_d while paused
                            // (e.g. after allow_paused_live_export drains prefix).
                            barrier_eof = true;
                            thread::sleep(Duration::from_millis(5));
                            continue;
                        }
                        barrier_eof = false;
                        landing_result_d.lock().unwrap().cancel_epoch(current_epoch);
                        let _ = demuxer.input_context.seek(0, 0..1);
                        epoch_d.fetch_add(1, Ordering::SeqCst);
                        sync_d.reset();
                        last_good_pos_sec = 0.0;
                        consecutive_read_errors = 0;
                        last_enqueued_video_dts_bits_d.store(0.0f64.to_bits(), Ordering::Relaxed);
                        buffer_gate_state = media_logic::buffer_gate::GateState::Read;
                    }
                    crate::demuxer::ReadPacketOutcome::Error(e) => {
                        if barrier_preroll {
                            prefix.fail();
                            media_logic::seek_landing::SeekLanding::terminate(&is_running_d, &landing_result_d);
                            break;
                        }
                        if barrier_preroll {
                            if !skip_invalid { report_skips(skip_epoch, skip_ledger, true, true, 2); }
                            skip_invalid = true;
                        }
                        // Distinguido de EOF nesta sessao
                        // (docs/NETWORK-IO-PERFORMANCE.md). O AVFormatContext
                        // realmente parece entrar num estado de erro "sticky"
                        // apos uma falha de I/O — um seek (pra qualquer lugar)
                        // e o jeito testado de desempacar isso, entao mantemos
                        // o seek, mas agora tentamos retomar PERTO de onde a
                        // sessao estava (last_good_pos_sec) em vez de sempre
                        // saltar pro byte 0 — ver READ_ERROR_MAX_RESUME_ATTEMPTS
                        // sobre por que reiniciar do zero em QUALQUER soluco de
                        // rede transitorio era o comportamento anterior (achado
                        // desta sessao, confirmado com rust/protocols/src/bin/speed_test.rs).
                        consecutive_read_errors += 1;
                        if consecutive_read_errors <= READ_ERROR_MAX_RESUME_ATTEMPTS {
                            crate::log_warn!(
                                "Demuxer: erro de leitura ({e}), retomando perto de {:.1}s (tentativa {}/{})",
                                last_good_pos_sec, consecutive_read_errors, READ_ERROR_MAX_RESUME_ATTEMPTS
                            );
                            landing_result_d.lock().unwrap().cancel_epoch(current_epoch);
                            let target_ts = (last_good_pos_sec * 1_000_000.0) as i64;
                            if let Err(_e) = demuxer.input_context.seek(target_ts, ..target_ts) {
                                let _ = demuxer.input_context.seek(target_ts, ..);
                            }
                            epoch_d.fetch_add(1, Ordering::SeqCst);
                            sync_d.update_master_clock(last_good_pos_sec);
                            last_enqueued_video_dts_bits_d
                                .store(last_good_pos_sec.to_bits(), Ordering::Relaxed);
                            buffer_gate_state = media_logic::buffer_gate::GateState::Read;
                            thread::sleep(media_logic::retry_backoff::backoff_with_jitter(
                                consecutive_read_errors,
                                READ_ERROR_BACKOFF_BASE,
                                READ_ERROR_BACKOFF_CAP,
                                cheap_rand_unit(),
                            ));
                        } else {
                            crate::log_warn!(
                                "Demuxer: erro de leitura persistente apos {consecutive_read_errors} tentativas ({e}), reiniciando do inicio"
                            );
                            landing_result_d.lock().unwrap().cancel_epoch(current_epoch);
                            let _ = demuxer.input_context.seek(0, 0..1);
                            epoch_d.fetch_add(1, Ordering::SeqCst);
                            sync_d.reset();
                            last_good_pos_sec = 0.0;
                            consecutive_read_errors = 0;
                            last_enqueued_video_dts_bits_d
                                .store(0.0f64.to_bits(), Ordering::Relaxed);
                            buffer_gate_state = media_logic::buffer_gate::GateState::Read;
                        }
                    }
                }
            }
            if barrier_preroll { report_skips(skip_epoch, skip_ledger, true, skip_invalid, 0); }
        });

        // Thread 2: Video Decoder
        let sync_v = sync_manager.clone();
        let video_present_pending_v = self.video_present_pending.clone();
        let audio_output_v = audio_output_clone.clone();
        let scheduled_start = Arc::new(ScheduledPlaybackRelease::new());
        let scheduled_start_v = scheduled_start.clone();
        let video_thread = thread::spawn(move || {
            VIDEO_THREAD_TID.store(unsafe { libc::gettid() }, Ordering::Relaxed);
            if let Some(sps) = sps_pps {
                let _ = video_decoder.decode_packet(&sps, 0, 2, |_| true, || {}, || true);
            }

            let mut current_epoch: u64 = 0;
            let mut preroll = media_logic::preroll::PrerollState::idle();
            let mut preview_landing = preview && !initial_playing;
            if initial_playing || preview_landing {
                preroll.begin();
            }
            let mut landing_target: Option<f64> = None;
            let mut catchup_packets: u32 = 0;
            // Marca troca de epoca (seek) pra detectar fila de video vazia logo em seguida (rede lenta).
            let mut last_epoch_change_at: Option<std::time::Instant> = None;
            // Frames que o MediaCodec ja decodificou mas ainda NAO foram
            // liberados/mostrados — seguram lugar no proprio pool de
            // buffers de saida do codec (nao sao copias). Existir isto e o
            // que permite continuar alimentando o proximo pacote de
            // entrada (abaixo) em vez de ficar preso num sleep unico
            // esperando a hora de mostrar o frame anterior — o sleep de
            // sincronismo (passo 2) agora so espera em fatias curtas
            // (PRESENT_WAIT_SLICE), voltando sempre pro passo de
            // alimentar entrada/drenar mais saida. Sempre tratada em
            // ordem FIFO, igual a ordem de apresentacao que o proprio
            // MediaCodec ja garante.
            let mut pending: std::collections::VecDeque<ndk::media::media_codec::OutputBuffer<'_>> =
                std::collections::VecDeque::new();
            const PRESENT_WAIT_SLICE: std::time::Duration = std::time::Duration::from_millis(10);

            // Libera (mostrando ou descartando) o frame mais antigo
            // pendente, atualizando a mesma telemetria (av_drift_ms,
            // acquire_latest_buffer) que o caminho antigo atualizava
            // inline no sync_callback.
            macro_rules! release_pending_front {
                ($render:expr) => {
                    if let Some(buf) = pending.pop_front() {
                        let pts_sec = buf.info().presentation_time_us() as f64 / 1_000_000.0;
                        let _ = video_decoder.release_output(buf, $render);
                        if $render {
                            if let Ok(mut tex) = texture_output_clone.lock() {
                                let _ = tex.acquire_latest_buffer();
                            }
                        }
                        let master_clock = sync_v.get_master_clock();
                        let inst_drift_ms = ((master_clock - pts_sec) * 1000.0)
                            .clamp(i32::MIN as f64, i32::MAX as f64);
                        let prev_drift_ms = av_drift_v.load(Ordering::Relaxed) as f64;
                        let smoothed_drift_ms = prev_drift_ms * 0.9 + inst_drift_ms * 0.1;
                        av_drift_v.store(
                            smoothed_drift_ms.clamp(i32::MIN as f64, i32::MAX as f64) as i32,
                            Ordering::Relaxed,
                        );
                    }
                };
            }

            loop {
                if !*is_running_v.lock().unwrap() {
                    break;
                }

                // Detecção e reset imediato de época: ao sofrer seek, epoch_v é incrementado.
                // Resetar imediatamente no topo do loop garante que:
                // 1) pending.clear() elimina frames decodificados velhos (ex.: PTS 60s) que,
                //    em seeks para trás, causariam atraso positivo (+50s) no decide_frame_action
                //    e livelock permanente (evitando que o passo 3 de leitura nunca fosse atingido).
                // 2) video_decoder.flush() descarta buffers em trânsito no hardware MediaCodec.
                // 3) preroll.begin() ativa awaiting_landing, permitindo que a thread continue
                //    e pouse mesmo com o playback pausado (!is_playing_v).
                let latest_epoch = epoch_v.load(Ordering::SeqCst);
                if latest_epoch != current_epoch {
                    current_epoch = latest_epoch;
                    let _ = video_decoder.flush();
                    pending.clear();
                    preview_landing = false;
                    preroll.begin();
                    landing_target = sync_seek_target_v.lock().unwrap().and_then(|(epoch, target, _)|
                        if epoch == current_epoch { Some(target) } else { None });
                    last_epoch_change_at = Some(std::time::Instant::now());
                }

                if !*is_playing_v.lock().unwrap() && !preroll.is_awaiting_landing() {
                    if let Some(plan) = scheduled_start_v.wait_for_due() {
                        scheduled_start_v.release_if_current(plan, || {
                            if *is_running_v.lock().unwrap() {
                                sync_v.update_master_clock(plan.target_position_sec);
                                sync_v.resume();
                                *is_playing_v.lock().unwrap() = true;
                                if let Ok(mut ao) = audio_output_v.lock() {
                                    if let Some(audio) = ao.as_mut() {
                                        let _ = audio.start();
                                    }
                                }
                                true
                            } else {
                                false
                            }
                        });
                    }
                    continue;
                }

                // 1. Drena tudo que o MediaCodec ja tiver pronto na saida,
                //    sem liberar nada ainda (try_dequeue_output nao
                //    bloqueia; para sozinho quando nao ha mais nada pronto
                //    agora — o teto de profundidade vem so do pool de
                //    buffers de saida do proprio hardware).
                while let Some(buf) = video_decoder.try_dequeue_output() {
                    pending.push_back(buf);
                }
                video_present_pending_v.store(pending.len() as u32, Ordering::Relaxed);

                // 2. Decide o que fazer com o frame mais antigo pendente
                let mut should_feed_input = pending.len() < 2;
                if let Some(front) = pending.front() {
                    let pts_sec = front.info().presentation_time_us() as f64 / 1_000_000.0;
                    let is_landing = preroll.is_awaiting_landing();
                    let master_clock = sync_v.get_master_clock();
                    let action = if is_landing && media_logic::preroll::before_sync_target(pts_sec, landing_target) {
                        media_logic::frame_timing::FrameAction::Drop
                    } else { media_logic::frame_timing::decide_frame_action(
                        pts_sec,
                        master_clock,
                        is_landing,
                        LATE_FRAME_RENDER_SKIP_SEC,
                    ) };
                    match action {
                        media_logic::frame_timing::FrameAction::WaitThenRender(d) => {
                            if d <= std::time::Duration::from_millis(15) {
                                std::thread::sleep(d);
                                release_pending_front!(true);
                                should_feed_input = false;
                            } else {
                                std::thread::sleep(PRESENT_WAIT_SLICE);
                            }
                        }
                        media_logic::frame_timing::FrameAction::Land => {
                            if !preview_landing && epoch_v.load(Ordering::SeqCst) == current_epoch {
                                let seek_landing_target = *sync_seek_target_v.lock().unwrap();
                                if let Some((epoch, target, id)) = seek_landing_target {
                                    if epoch == current_epoch && id != 0 {
                                        let (candidate, sealed) = record_video_candidate_and_update(
                                            &is_playing_v, &landing_result_v, current_epoch, id, target, pts_sec,
                                        );
                                        if candidate {
                                            crate::log_info!("joint_seek: video_candidate epoch={current_epoch}");
                                        }
                                        if sealed {
                                            crate::log_info!("joint_seek: sealed_by_video epoch={current_epoch}");
                                        }
                                    }
                                }
                            }
                            preroll.take_landing();
                            media_logic::sync_diagnostics::record(media_logic::sync_diagnostics::Event::Landing { epoch: current_epoch as u64, pts: pts_sec, master: master_clock });
                            crate::log_info!("PlaybackTiming frame_landing epoch={current_epoch} frame_pts={pts_sec:.3} master_before={master_clock:.3}");
                            let trace = if !preview_landing { anchor_trace_v.as_ref().and_then(|(generation, budget)| budget.video().map(|sequence| (*generation, sequence, sync_v.get_master_clock()))) } else { None };
                            if !preview_landing { sync_v.update_master_clock(pts_sec); }
                            if let Some((generation, sequence, before)) = trace {
                                media_logic::sync_diagnostics::record(media_logic::sync_diagnostics::Event::VideoAnchor { generation, epoch: current_epoch, sequence, pts: pts_sec, before, after: sync_v.get_master_clock() });
                            }
                            preview_landing = false;
                            release_pending_front!(true);
                            should_feed_input = false;
                        }
                        media_logic::frame_timing::FrameAction::RenderNow => {
                            release_pending_front!(true);
                            should_feed_input = false;
                        }
                        media_logic::frame_timing::FrameAction::Drop => {
                            release_pending_front!(false);
                            should_feed_input = false;
                        }
                    }
                }

                // Se acabamos de renderizar/descartar ou se já temos frames
                // decodificados suficientes em fila (>= 2), voltamos imediatamente
                // ao passo 1 para manter o ritmo de apresentação estável e pontual.
                if !should_feed_input && !pending.is_empty() {
                    continue;
                }

                // 3. Alimenta o proximo pacote de entrada — timeout curto (2ms)
                //    se ja ha algo pendente aguardando a hora certa, pra
                //    voltar logo ao passo 2; timeout normal (50ms) se nao
                //    ha nada pendente (nada a perder esperando mais).
                let recv_timeout = if pending.is_empty() {
                    std::time::Duration::from_millis(50)
                } else {
                    std::time::Duration::from_millis(2)
                };
                match video_rx.recv_timeout(recv_timeout) {
                    Ok(tagged) => {
                        // Descontado incondicionalmente, mesmo se o pacote for de
                        // uma epoca velha e descartado logo abaixo — ele saiu
                        // fisicamente do canal de qualquer jeito, entao o gate de
                        // buffer (rodando na thread de demux) precisa saber.
                        let packet_len = tagged.packet.data().map(|d| d.len()).unwrap_or(0) as u64;
                        saturating_sub_u64(&video_bytes_queued_v, packet_len);
                        if tagged.epoch < current_epoch {
                            continue;
                        }
                        if tagged.epoch > current_epoch {
                            current_epoch = tagged.epoch;
                            let _ = video_decoder.flush();
                            // Pos-flush, qualquer OutputBuffer ainda pendente
                            // aponta pra um indice que o MediaCodec ja
                            // invalidou/reclamou internamente — descartar SEM
                            // chamar release_output neles (seria usar um
                            // handle morto; flush() ja cuida de liberar esses
                            // slots do lado do codec).
                            pending.clear();
                            preview_landing = false;
                            preroll.begin();
                            landing_target = sync_seek_target_v.lock().unwrap().and_then(|(epoch, target, _)|
                                if epoch == current_epoch { Some(target) } else { None });
                            last_epoch_change_at = Some(std::time::Instant::now());
                        }
                        let packet = tagged.packet;

                        let was_active = preroll.is_active();
                        if was_active {
                            catchup_packets += 1;
                        }

                        let pts = packet.pts().unwrap_or(0);
                        let pts_sec = pts as f64 * video_time_base;
                        let lag = sync_v.get_master_clock() - pts_sec;
                        if !was_active && lag > CATCH_UP_SKIP_THRESHOLD_SEC && packet.is_key() {
                            crate::log_info!(
                                "Video catch-up: retomando decode na keyframe (lag era {lag:.2}s)"
                            );
                        }
                        if preroll.should_skip_packet(
                            packet.is_key(),
                            lag,
                            CATCH_UP_SKIP_THRESHOLD_SEC,
                        ) {
                            continue;
                        }

                        if let Some(data) = packet.data() {
                            let frame_data = if video_is_nal_based {
                                crate::nal::convert_avcc_to_annexb(data)
                            } else {
                                data.to_vec()
                            };
                            // MediaCodec espera presentationTimeUs expressamente em MICROSSEGUNDOS (us).
                            // Em conteineres como Matroska (MKV), video_time_base e 1/1000 (ms).
                            // Converter pts para microssegundos reais evita que drivers como Qualcomm C2
                            // interpretem o delta de ~42ms como 42us e superestimem o framerate para 23809 fps.
                            let pts_us = (pts_sec * 1_000_000.0).max(0.0) as i64;
                            let _ = video_decoder.feed_input(
                                &frame_data,
                                pts_us,
                                0,
                                // Sob pressão (entrada cheia porque estamos
                                // segurando saída pendente demais): só alivia
                                // descartando se houver excesso de buffers retidos (>= 4).
                                // Durante operação normal com fila curta, NUNCA
                                // ejeta frames prematuramente na tela fora da ordem do PTS.
                                || {
                                    if pending.len() >= 4 {
                                        release_pending_front!(false);
                                    }
                                },
                                || *is_running_v.lock().unwrap(),
                            );
                            if was_active && !preroll.is_active() {
                                if let Some(start) = seek_started_at_v.lock().unwrap().take() {
                                    let ms = start.elapsed().as_millis().min(u128::from(u32::MAX))
                                        as u32;
                                    seek_latency_v.store(ms, Ordering::Relaxed);
                                    crate::log_info!(
                                        "seek: preroll_input_complete={ms}ms catchup_packets={catchup_packets} (not display presentation)"
                                    );
                                }
                                catchup_packets = 0;
                            }
                        }
                    }
                    Err(crossbeam_channel::RecvTimeoutError::Timeout) => {
                        if let Some(t) = last_epoch_change_at {
                            if t.elapsed() < std::time::Duration::from_secs(3) {
                                crate::log_warn!(
                                    "seek: fila de video vazia {}ms apos epoca mudar",
                                    t.elapsed().as_millis()
                                );
                            }
                        }
                    }
                    Err(crossbeam_channel::RecvTimeoutError::Disconnected) => {}
                }
            }
        });

        // Thread 3: Audio Decoder
        let sync_a = sync_manager.clone();
        let speed_bits_a = self.speed_bits.clone();
        let audio_output_for_thread = audio_output_clone.clone();

        let mut audio_sender = None;
        if let Ok(out_guard) = audio_output_clone.lock() {
            if let Some(out) = out_guard.as_ref() {
                audio_sender = Some(out.get_sender());
            }
        }

        let audio_thread = thread::spawn(move || {
            AUDIO_THREAD_TID.store(unsafe { libc::gettid() }, Ordering::Relaxed);
            let mut export_tap = match (export_options, export_time_base) {
                (Some((options, status)), Some((num, den))) => crate::encoded_audio_export::Tap::start(
                    options, status, num, den, sync_a.clone(), epoch_a.clone(),
                    is_playing_a.clone(), is_running_a.clone(), speed_bits_a.clone()),
                (Some((_, status)), None) => { crate::log_info!("audio_lab: unsupported_selected_stream"); crate::encoded_audio_export::unsupported(&status); None },
                _ => None,
            };
            let mut current_epoch: u64 = 0;
            let mut applied_speed = 1.0f32;
            let mut last_good_audio_pts: i64 = 0;
            let mut audio_landing_target: Option<f64> = None;
            let mut applied_delay_ms: i32 = 0;
            let mut pending_drop_frames: usize = 0;
            // Compressed packets stay owned here until scheduled playback
            // begins. The live sender may receive a bounded copy while the
            // handset output remains paused and route-muted.
            let mut prestarted_audio = VecDeque::<TaggedPacket>::new();
            let mut prestarted_audio_bytes = 0usize;
            let mut pending_paused_audio: Option<TaggedPacket> = None;
            let mut pending_paused_audio_deferred = false;
            let mut live_prebuffer_anchor: Option<f64> = None;
            let layout = audio_decoder
                .as_ref()
                .map(|ad| ad.channel_layout())
                .unwrap_or(media_logic::spatial_audio::AudioChannelLayout::Stereo);
            let mut spatial_processor =
                media_logic::spatial_audio::SpatialAudioProcessor::new(layout, 48000.0);
            let mut binaural_buffer = Vec::with_capacity(4096);

            // Reconstruir o resampler descarta o historico interno do filtro
            // FIR, o que gera um pequeno estalo/transiente a cada troca. O
            // slider de velocidade dispara onProgressChanged (e portanto
            // set_speed) dezenas de vezes por segundo enquanto o usuario
            // arrasta — sem essa espera minima entre reconstrucoes, isso
            // vira uma sequencia de estalos que soa como chiado/estatica.
            let mut last_speed_change = std::time::Instant::now()
                .checked_sub(std::time::Duration::from_secs(1))
                .unwrap_or_else(std::time::Instant::now);
            const MIN_SPEED_CHANGE_INTERVAL: std::time::Duration =
                std::time::Duration::from_millis(200);

            loop {
                if !*is_running_a.lock().unwrap() {
                    break;
                }

                // Verificação de época no topo do loop: garante flush imediato do decoder
                // e da saída de áudio Oboe mesmo se o reprodutor estiver pausado.
                let latest_epoch = epoch_a.load(Ordering::SeqCst);
                if latest_epoch != current_epoch {
                    current_epoch = latest_epoch;
                    while let Some(tagged) = prestarted_audio.pop_front() {
                        saturating_sub_u64(&audio_bytes_queued_a,
                            tagged.packet.data().map(|data| data.len()).unwrap_or(0) as u64);
                    }
                    prestarted_audio_bytes = 0;
                    live_prebuffer_anchor = None;
                    if pending_paused_audio.as_ref().map_or(false, |tagged| tagged.epoch != current_epoch) {
                        if let Some(tagged) = pending_paused_audio.take() {
                            saturating_sub_u64(&audio_bytes_queued_a,
                                tagged.packet.data().map(|data| data.len()).unwrap_or(0) as u64);
                        }
                    }
                    pending_paused_audio_deferred = false;
                    audio_landing_target = sync_seek_target_a.lock().unwrap().and_then(|(epoch, target, _)|
                        if epoch == current_epoch { Some(target) } else { None });
                    last_good_audio_pts = 0;
                    if let Some(ref mut ad) = audio_decoder {
                        ad.flush();
                    }
                    let audio_reset_ready = match audio_output_for_thread.lock() {
                        Ok(out_guard) => {
                            if let Some(out) = out_guard.as_ref() {
                                if out.flush().is_err() {
                                    crate::log_info!("audio output flush failed; requesting playback generation stop");
                                    media_logic::seek_landing::SeekLanding::terminate(&is_running_a, &landing_result_a);
                                    break;
                                }
                                audio_sender = Some(out.get_sender());
                            }
                            // Missing decoder/output on an audio stream is an
                            // initialization failure, not a proven silent route.
                            !audio_stream_present || (audio_decoder.is_some() && out_guard.is_some())
                        }
                        Err(_) => {
                            media_logic::seek_landing::SeekLanding::terminate(&is_running_a, &landing_result_a);
                            break;
                        }
                    };
                    if audio_reset_ready {
                        let sealed = record_audio_reset_and_update(
                            &is_playing_a, &landing_result_a, current_epoch,
                        );
                        crate::log_info!("joint_seek: audio_reset epoch={current_epoch}");
                        if sealed {
                            crate::log_info!("joint_seek: sealed_by_audio epoch={current_epoch}");
                        }
                    } else {
                        crate::log_warn!("joint_seek: audio_unavailable epoch={current_epoch}");
                    }
                }

                if export_tap.as_ref().map_or(false, |tap| tap.is_terminal()) {
                    // Cancellation and sender failure are published through the
                    // exact route status. Drop the old tap before processing a
                    // subsequent attach request in this paused session.
                    export_tap = None;
                    for tagged in &mut prestarted_audio { tagged.queued_to_sender = false; }
                    if let Some(tagged) = pending_paused_audio.as_mut() { tagged.queued_to_sender = false; }
                    pending_paused_audio_deferred = false;
                    live_prebuffer_anchor = None;
                    crate::log_info!("audio_lab: retired_terminal_sender");
                }

                if let Ok((path, expected_epoch, binding, reply)) = lab_attach_rx.try_recv() {
                    let is_playing = *is_playing_a.lock().unwrap();
                    let tap_present = export_tap.is_some();
                    let epoch_matches = current_epoch == expected_epoch;
                    let generation_matches = epoch_a.load(Ordering::SeqCst) == expected_epoch;
                    let valid = !is_playing && !tap_present && epoch_matches && generation_matches;
                    if !valid {
                        crate::log_info!("audio_lab: attach worker state_rejected playing={is_playing} tap_present={tap_present} epoch_match={epoch_matches} generation_match={generation_matches}");
                    }
                    let attached = if valid {
                        match export_time_base {
                            Some((num, den)) => match crate::encoded_audio_export::take_post_seek_options(&path, &binding) {
                                Some((options, status)) => {
                                    export_tap = crate::encoded_audio_export::Tap::start(options, status, num, den,
                                        sync_a.clone(), epoch_a.clone(), is_playing_a.clone(), is_running_a.clone(), speed_bits_a.clone());
                                    let attached = export_tap.is_some() && epoch_a.load(Ordering::SeqCst) == expected_epoch;
                                    if !attached {
                                        crate::log_info!("audio_lab: attach sender_start_or_epoch_rejected");
                                    }
                                    attached
                                }
                                None => false,
                            },
                            None => {
                                crate::log_info!("audio_lab: attach audio_time_base_missing");
                                false
                            }
                        }
                    } else { false };
                    if !attached { crate::encoded_audio_export::cancel_if_current(&binding); }
                    if reply.send(attached).is_err() { crate::encoded_audio_export::cancel_if_current(&binding); }
                }

                if !*is_playing_a.lock().unwrap() {
                    let live_prebuffer_armed = export_tap.as_ref()
                        .map_or(false, |tap| tap.live_prestart_armed());
                    if live_prebuffer_armed && !pending_paused_audio_deferred {
                        // A terminal sender may be replaced while the movie is
                        // still paused. Requeue retained packets to the new tap
                        // before consuming any later compressed packets.
                        if let Some(tagged) = prestarted_audio.iter_mut()
                            .find(|tagged| !tagged.queued_to_sender) {
                            if let Some(tap) = export_tap.as_mut() {
                                let queued = tap.packet(current_epoch, &tagged.packet);
                                tagged.queued_to_sender = queued;
                            }
                            std::thread::sleep(std::time::Duration::from_millis(10));
                            continue;
                        }

                        let candidate = pending_paused_audio.take()
                            .or_else(|| audio_rx.try_recv().ok());
                        if let Some(mut tagged) = candidate {
                            let packet_len = tagged.packet.data().map(|data| data.len()).unwrap_or(0);
                            if tagged.epoch < current_epoch {
                                saturating_sub_u64(&audio_bytes_queued_a, packet_len as u64);
                                continue;
                            }
                            if tagged.epoch > current_epoch {
                                pending_paused_audio = Some(tagged);
                                pending_paused_audio_deferred = false;
                                std::thread::sleep(std::time::Duration::from_millis(10));
                                continue;
                            }

                            let packet_pts_sec = tagged.packet.pts()
                                .map(|pts| pts as f64 * audio_time_base);
                            if packet_pts_sec.map_or(false, |pts| {
                                media_logic::preroll::before_sync_target(pts, audio_landing_target)
                            }) {
                                // Decode seek preroll to prime the local codec;
                                // do not send it to the server or queue it for
                                // local output after the scheduled start.
                                if let Some(ref mut decoder) = audio_decoder {
                                    let _ = decoder.decode(&tagged.packet);
                                }
                                saturating_sub_u64(&audio_bytes_queued_a, packet_len as u64);
                                continue;
                            }

                            let master = sync_a.get_master_clock();
                            if !master.is_finite() {
                                pending_paused_audio = Some(tagged);
                                pending_paused_audio_deferred = true;
                                std::thread::sleep(std::time::Duration::from_millis(25));
                                continue;
                            }
                            let requested_floor = audio_landing_target
                                .filter(|target| target.is_finite())
                                .unwrap_or(master)
                                .max(master);
                            let anchor = *live_prebuffer_anchor.get_or_insert(requested_floor);
                            if packet_pts_sec.map_or(false, |pts| {
                                pts > anchor + crate::encoded_audio_export::LIVE_PRESTART_AHEAD_SECONDS
                            }) || prestarted_audio.len() >= LIVE_PREBUFFER_MAX_PACKETS ||
                                packet_len > LIVE_PREBUFFER_MAX_BYTES.saturating_sub(prestarted_audio_bytes) {
                                // Keep the first packet beyond the bounded
                                // pre-roll at the head of the active queue.
                                pending_paused_audio = Some(tagged);
                                pending_paused_audio_deferred = true;
                                std::thread::sleep(std::time::Duration::from_millis(25));
                                continue;
                            }

                            let queued_to_sender = packet_pts_sec.is_some() &&
                                export_tap.as_mut().map_or(false, |tap| {
                                    tap.packet(current_epoch, &tagged.packet)
                                });
                            tagged.queued_to_sender = queued_to_sender;
                            prestarted_audio_bytes = prestarted_audio_bytes.saturating_add(packet_len);
                            prestarted_audio.push_back(tagged);
                            continue;
                        }
                    }
                    std::thread::sleep(std::time::Duration::from_millis(25));
                    continue;
                }

                let tagged = if let Some(tagged) = prestarted_audio.pop_front() {
                    prestarted_audio_bytes = prestarted_audio_bytes.saturating_sub(
                        tagged.packet.data().map(|data| data.len()).unwrap_or(0));
                    Some(tagged)
                } else if let Some(tagged) = pending_paused_audio.take() {
                    Some(tagged)
                } else {
                    audio_rx.recv_timeout(std::time::Duration::from_millis(50)).ok()
                };
                if let Some(tagged) = tagged {
                    let packet_len = tagged.packet.data().map(|d| d.len()).unwrap_or(0) as u64;
                    saturating_sub_u64(&audio_bytes_queued_a, packet_len);
                    if tagged.epoch < current_epoch {
                        continue;
                    }
                    if tagged.epoch > current_epoch {
                        current_epoch = tagged.epoch;
                        while let Some(staged) = prestarted_audio.pop_front() {
                            saturating_sub_u64(&audio_bytes_queued_a,
                                staged.packet.data().map(|data| data.len()).unwrap_or(0) as u64);
                        }
                        prestarted_audio_bytes = 0;
                        live_prebuffer_anchor = None;
                        if let Some(staged) = pending_paused_audio.take() {
                            saturating_sub_u64(&audio_bytes_queued_a,
                                staged.packet.data().map(|data| data.len()).unwrap_or(0) as u64);
                        }
                        pending_paused_audio_deferred = false;
                        audio_landing_target = sync_seek_target_a.lock().unwrap().and_then(|(epoch, target, _)|
                            if epoch == current_epoch { Some(target) } else { None });
                        last_good_audio_pts = 0;
                        applied_delay_ms = 0;
                        pending_drop_frames = 0;
                        if let Some(ref mut ad) = audio_decoder {
                            ad.flush();
                        }
                        let audio_reset_ready = match audio_output_for_thread.lock() {
                            Ok(out_guard) => {
                                if let Some(out) = out_guard.as_ref() {
                                    if out.flush().is_err() {
                                        crate::log_info!("audio output flush failed; requesting playback generation stop");
                                        media_logic::seek_landing::SeekLanding::terminate(&is_running_a, &landing_result_a);
                                        break;
                                    }
                                    audio_sender = Some(out.get_sender());
                                }
                                !audio_stream_present || (audio_decoder.is_some() && out_guard.is_some())
                            }
                            Err(_) => {
                                media_logic::seek_landing::SeekLanding::terminate(&is_running_a, &landing_result_a);
                                break;
                            }
                        };
                        if audio_reset_ready {
                            let sealed = record_audio_reset_and_update(
                                &is_playing_a, &landing_result_a, current_epoch,
                            );
                            if sealed {
                                crate::log_info!("joint_seek: sealed_by_audio epoch={current_epoch}");
                            }
                        }
                    }
                    let packet = tagged.packet;

                    // Tap the selected encoded packet before decoding or spatial
                    // processing; never consume the original or block playback.
                    if !tagged.queued_to_sender {
                      if let Some(ref mut tap) = export_tap {
                        let before_target = packet.pts().map(|pts| pts as f64 * audio_time_base)
                            .map_or(false, |pts| media_logic::preroll::before_sync_target(pts, audio_landing_target));
                        if !before_target && epoch_a.load(Ordering::SeqCst) == current_epoch {
                            let _ = tap.packet(current_epoch, &packet);
                        }
                      }
                    }

                    if let Some(ref mut ad) = audio_decoder {
                        let desired_speed = f32::from_bits(speed_bits_a.load(Ordering::Relaxed));
                        if (desired_speed - applied_speed).abs() > 0.01
                            && last_speed_change.elapsed() >= MIN_SPEED_CHANGE_INTERVAL
                        {
                            if ad.set_speed(desired_speed).is_ok() {
                                applied_speed = desired_speed;
                                last_speed_change = std::time::Instant::now();
                            }
                        }

                        if let Ok(samples) = ad.decode(&packet) {
                            if !samples.is_empty() {
                                let pts = packet
                                    .pts()
                                    .or_else(|| packet.dts())
                                    .unwrap_or(last_good_audio_pts);
                                last_good_audio_pts = pts;
                                let pts_sec = pts as f64 * audio_time_base;
                                // Decode preroll to prime the codec, but do not
                                // queue old audio or let it reset the seek clock.
                                if media_logic::preroll::before_sync_target(pts_sec, audio_landing_target) {
                                    continue;
                                }
                                audio_landing_target = None;

                                // Compensação de latência do buffer de áudio:
                                // O buffer do AudioOutput (bounded 48000 amostras) retém até 0,5s
                                // de som à frente. Subtraímos essa profundidade de fila para que o
                                // master_clock reflita o som que está efetivamente saindo nos fones agora.
                                let desired_delay_ms = audio::route_mute::shared_route_mute().local_delay_ms();
                                if desired_delay_ms != applied_delay_ms {
                                    let delta_ms = desired_delay_ms - applied_delay_ms;
                                    applied_delay_ms = desired_delay_ms;
                                    let delta_frames = (delta_ms.abs() as usize) * 48;
                                    if delta_ms > 0 {
                                        // Advance Quest local headphones + master_clock (+ms -> Denon sounds later).
                                        pending_drop_frames = pending_drop_frames.saturating_add(delta_frames);
                                    } else if delta_frames <= pending_drop_frames {
                                        pending_drop_frames -= delta_frames;
                                    } else {
                                        // Delay Quest local headphones + master_clock (-ms -> Denon sounds earlier).
                                        let insert_frames = (delta_frames - pending_drop_frames).min(24000);
                                        pending_drop_frames = 0;
                                        if let Some(sender) = &audio_sender {
                                            for _ in 0..insert_frames {
                                                loop {
                                                    if !*is_running_a.lock().unwrap()
                                                        || epoch_a.load(Ordering::SeqCst) != current_epoch { break; }
                                                    if !*is_playing_a.lock().unwrap() {
                                                        thread::sleep(Duration::from_millis(2));
                                                        continue;
                                                    }
                                                    match sender.try_send((0.0f32, 0.0f32)) {
                                                        Ok(()) => break,
                                                        Err(audio::output_queue::SendError::Full) => thread::sleep(Duration::from_millis(2)),
                                                        Err(_) => break,
                                                    }
                                                }
                                            }
                                        }
                                    }
                                    crate::log_info!("SharedSync local_delay_applied delay_ms={applied_delay_ms} pending_drop_frames={pending_drop_frames}");
                                }

                                let queued_samples =
                                    audio_sender.as_ref().map(|s| s.len() * 2).unwrap_or(0);
                                let acoustic_pts = (media_logic::sync::acoustic_audio_pts(
                                    pts_sec,
                                    queued_samples,
                                    48000,
                                    2,
                                    applied_speed as f64,
                                ) + (f64::from(applied_delay_ms) / 1000.0)).max(0.0);
                                let trace = anchor_trace_a.as_ref().and_then(|(generation, budget)| budget.audio().map(|sequence| (*generation, sequence, sync_a.get_master_clock())));
                                sync_a.update_audio_pts(acoustic_pts);
                                if let Some((generation, sequence, before)) = trace {
                                    media_logic::sync_diagnostics::record(media_logic::sync_diagnostics::Event::AudioAnchor {
                                        generation, epoch: current_epoch, sequence,
                                        packet_pts: packet.pts(), packet_dts: packet.dts(), time_base: audio_time_base,
                                        chosen_pts: pts_sec, queue_samples: queued_samples,
                                        queue_sec: queued_samples as f64 / 96000.0, decoded_samples: samples.len(),
                                        speed: applied_speed as f64, anchor: acoustic_pts, before, after: sync_a.get_master_clock(),
                                    });
                                }

                                let head_rot =
                                    media_logic::spatial_audio::get_global_head_orientation();
                                let spatial_mode =
                                    media_logic::spatial_audio::get_global_spatial_mode();
                                let head_tracking =
                                    media_logic::spatial_audio::get_global_head_tracking_enabled();

                                spatial_processor.set_mode(spatial_mode);
                                spatial_processor.set_head_tracking_enabled(head_tracking);
                                spatial_processor.process(&samples, head_rot, &mut binaural_buffer);

                                if let Some(sender) = &audio_sender {
                                    let calib_mode = audio::route_mute::shared_route_mute().auto_calib_mode();
                                    'frames: for (frame_idx, raw_frame) in audio::stereo_frames::frames(&binaural_buffer).enumerate() {
                                        if pending_drop_frames > 0 {
                                            pending_drop_frames -= 1;
                                            continue 'frames;
                                        }
                                        let frame = if calib_mode == 2 {
                                            (0.0f32, 0.0f32)
                                        } else if calib_mode == 1 {
                                            let sample_t = pts_sec + (frame_idx as f64 / 48_000.0);
                                            let s = audio::route_mute::auto_calib_downchirp_sample(sample_t);
                                            (s, s)
                                        } else {
                                            raw_frame
                                        };
                                        loop {
                                            if !*is_running_a.lock().unwrap()
                                                || epoch_a.load(Ordering::SeqCst) != current_epoch { break; }
                                            if !*is_playing_a.lock().unwrap() {
                                                thread::sleep(Duration::from_millis(2));
                                                continue;
                                            }
                                            match sender.try_send(frame) {
                                                Ok(()) => break,
                                                Err(audio::output_queue::SendError::Full) => thread::sleep(Duration::from_millis(2)),
                                                Err(_) => break 'frames,
                                            }
                                        }
                                        if !*is_running_a.lock().unwrap()
                                            || epoch_a.load(Ordering::SeqCst) != current_epoch { break; }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        });

        self.session = Some(PlaybackSession {
            generation,
            demux_thread: Some(demux_thread),
            video_thread: Some(video_thread),
            audio_thread: Some(audio_thread),
            command_tx,
            lab_attach_tx,
            epoch,
            sync_seek_target,
            scheduled_start,
        });

        self.movie_fps = video_fps;

        Ok(())
    }

    /// Aplica play/pause tanto ao estado das threads de decodificacao
    /// quanto ao SyncManager e ao stream de audio (Oboe) — os tres
    /// precisam ficar em sincronia, senao o audio continua tocando
    /// sozinho enquanto o video pausa (ou vice-versa).
    fn set_playing(&mut self, playing: bool) {
        if let Some(session) = &self.session {
            session.scheduled_start.cancel(None);
            session.set_playing(playing);
        }

        if playing {
            self.sync_manager.resume();
        } else {
            self.sync_manager.pause();
        }

        if let Ok(mut ao) = self.audio_output.lock() {
            if let Some(audio) = ao.as_mut() {
                if playing {
                    let _ = audio.start();
                } else {
                    let _ = audio.pause();
                }
            }
        }
    }

    pub fn play(&mut self) {
        self.set_playing(true);
    }

    /// Install a cancellable client-monotonic release on this exact paused,
    /// native-muted preload. The video thread alone changes its shared clock.
    pub fn schedule_preloaded_start(&self, request_id: i64,
                                    deadline_monotonic_ns: i64,
                                    target_position_sec: f64) -> i32 {
        let muted_live_route = audio::route_mute::shared_route_mute().is_armed_any();
        if (self.local_audio && !muted_live_route) || self.is_playing() {
            return SCHEDULED_START_STATUS_FAILED;
        }
        let Some(session) = self.session.as_ref() else { return SCHEDULED_START_STATUS_FAILED; };
        session.scheduled_start.arm(
            request_id, deadline_monotonic_ns, target_position_sec)
    }

    pub fn authorize_preloaded_start(&self, request_id: i64) -> bool {
        self.session.as_ref().map_or(false, |session|
            session.scheduled_start.authorize(request_id))
    }

    pub fn cancel_preloaded_start(&self, request_id: i64) {
        if let Some(session) = self.session.as_ref() {
            session.scheduled_start.cancel(Some(request_id));
        }
    }

    pub fn preloaded_start_status(&self, request_id: i64) -> i32 {
        self.session.as_ref().map_or(SCHEDULED_START_STATUS_STALE, |session|
            session.scheduled_start.status_for(request_id))
    }

    /// Estado real da sessao atual (nao um espelho otimista do lado
    /// Kotlin) — usado pela UI pra reagir a QUALQUER caminho que mude o
    /// play/pause (botao na tela, botao do controle VR, auto-pause por
    /// perda de foco), nao so o clique direto no botao. Ver
    /// get_playback_is_playing em rust/bridge/src/lib.rs.
    pub fn is_playing(&self) -> bool {
        self.session
            .as_ref()
            .map(|s| s.is_playing())
            .unwrap_or(false)
    }

    /// Volume vai de 0.0 (mudo) a 1.0 (100%); valores fora do range sao
    /// truncados. Persiste entre trocas de video (ver campo `volume`).
    pub fn set_volume(&mut self, volume: f32) {
        self.volume = media_logic::playback_params::clamp_volume(volume);
        if let Ok(ao) = self.audio_output.lock() {
            if let Some(audio) = ao.as_ref() {
                audio.set_volume(self.volume);
            }
        }
    }

    /// F4: contador cumulativo de underruns de audio (ver AudioOutput::get_underrun_count) —
    /// 0 se ainda nao ha AudioOutput (antes do primeiro load_at(), ou lock contestado).
    pub fn get_audio_underrun_count(&self) -> u64 {
        if let Ok(ao) = self.audio_output.lock() {
            if let Some(audio) = ao.as_ref() {
                return audio.get_underrun_count();
            }
        }
        0
    }

    pub fn get_volume(&self) -> f32 {
        self.volume
    }

    /// 0.5x a 2.0x. Efeito em tempo real (nao precisa de reload): a
    /// thread de audio da sessao atual detecta a mudanca e reconstroi o
    /// resampler (ver AudioDecoder::set_speed). Sem preservacao de pitch
    /// (efeito "fita acelerada/desacelerada") — time-stretching de
    /// qualidade fica fora do escopo do MVP. Para arquivos sem trilha de
    /// audio, o SyncManager usa a mesma velocidade no fallback de
    /// wall-clock, entao o video tambem acompanha corretamente.
    pub fn set_speed(&mut self, speed: f32) {
        let clamped = media_logic::playback_params::clamp_speed(speed);
        self.speed_bits.store(clamped.to_bits(), Ordering::Relaxed);
    }

    pub fn get_speed(&self) -> f32 {
        f32::from_bits(self.speed_bits.load(Ordering::Relaxed))
    }

    /// Numero de trilhas de audio do arquivo carregado atualmente (0 se
    /// nada foi carregado ainda ou o arquivo nao tem audio).
    pub fn audio_track_count(&self) -> usize {
        self.audio_track_count
    }

    /// Seleciona a trilha de audio pela posicao ordinal (0 = primeira).
    /// So tem efeito no PROXIMO load_at() — nao troca a trilha "ao vivo"
    /// no meio da reproducao (isso exigiria recriar o AudioDecoder e o
    /// AudioOutput sem interromper a sessao). Combine com seek() ou
    /// cycle_audio_track() para aplicar imediatamente.
    pub fn select_audio_track(&mut self, ordinal: usize) {
        self.desired_audio_track = ordinal;
    }

    /// Avanca para a proxima trilha de audio (com wrap-around) e recarrega
    /// o video na posicao atual para aplicar a troca. Usa stop()+load_at()
    /// direto (nao seek()): so um reload reconfigura o AudioDecoder pro stream novo.
    pub fn cycle_audio_track(&mut self) {
        if self.audio_track_count <= 1 {
            return;
        }
        self.desired_audio_track = (self.desired_audio_track + 1) % self.audio_track_count;
        let (current_position, _) = self.get_progress();
        let Some(path) = self.current_path.clone() else {
            return;
        };
        let was_playing = self.is_playing();
        self.stop();
        // Erro descartado de proposito: cycle_audio_track() nao tem
        // caminho de reporte pro usuario (diferente de seek_video_playback,
        // ver bridge/lib.rs) — trocar de trilha e uma acao secundaria, uma
        // falha aqui nao deveria virar um erro de playback "principal".
        let _ = self.load_at(&path, current_position);
        if !was_playing {
            self.pause();
        }
    }

    pub fn pause(&mut self) {
        self.set_playing(false);
    }

    pub fn on_focus_lost(&mut self) {
        if self
            .session
            .as_ref()
            .map(|s| s.is_playing())
            .unwrap_or(false)
        {
            self.auto_paused = true;
            self.pause();
        }
    }

    pub fn on_focus_gained(&mut self) {
        if self.auto_paused {
            self.auto_paused = false;
            self.play();
        }
    }

    pub fn get_current_frame(&self) -> *mut std::os::raw::c_void {
        if let Ok(mut tex) = self.texture_output.lock() {
            // Tenta adquirir o frame mais recente liberado pelo MediaCodec/Surface
            // para entrega com latência zero ao render loop do OpenXR (C++).
            if let Some(buffer) = tex.acquire_latest_buffer() {
                return buffer.as_ptr() as *mut std::os::raw::c_void;
            }
            if let Some(buffer) = tex.current_buffer.as_ref() {
                return buffer.as_ptr() as *mut std::os::raw::c_void;
            }
        }
        std::ptr::null_mut()
    }

    /// Debug (docs/DEBUGGING.md) — ver comentario em TextureOutput::frames_decoded.
    /// Conta frames APRESENTADOS (renderizados), nao frames que o MediaCodec
    /// produziu — ver get_frames_output_count() pra essa distincao.
    pub fn get_frames_decoded_count(&self) -> u64 {
        self.texture_output
            .lock()
            .map(|tex| tex.frames_decoded)
            .unwrap_or(0)
    }

    /// Debug (docs/DEBUGGING.md) — total de buffers de saida que o
    /// MediaCodec realmente desenfileirou, independente do callback de sync
    /// decidir renderizar ou descartar. Ground truth do throughput real do
    /// decoder — ver HwDecoder::metrics().
    pub fn get_frames_output_count(&self) -> u64 {
        self.frames_output
            .as_ref()
            .map(|a| a.load(Ordering::Relaxed))
            .unwrap_or(0)
    }

    /// Debug (docs/DEBUGGING.md) — frames que o MediaCodec produziu mas o
    /// callback de sync descartou por atraso (LATE_FRAME_RENDER_SKIP_SEC).
    pub fn get_frames_dropped_count(&self) -> u64 {
        self.frames_dropped
            .as_ref()
            .map(|a| a.load(Ordering::Relaxed))
            .unwrap_or(0)
    }

    /// Debug (docs/DEBUGGING.md) — quantos pacotes de video estao
    /// bufferizados entre a thread de demux e a de decode agora. Perto de 0
    /// de forma sustentada = a thread de demux nao esta acompanhando o
    /// consumo (rede lenta ou travada); alto e estavel = normal.
    pub fn get_video_queue_depth(&self) -> u32 {
        self.video_queue
            .as_ref()
            .map(|s| s.len() as u32)
            .unwrap_or(0)
    }

    /// Debug (docs/DEBUGGING.md) — quantos frames o MediaCodec ja
    /// decodificou mas a video_thread ainda nao liberou/mostrou (ver
    /// comentario em `video_present_pending`). Pendurando perto do maximo
    /// do pool de output buffers do hardware de forma sustentada =
    /// apresentacao nao esta acompanhando o decode.
    pub fn get_video_presentation_pending(&self) -> u32 {
        self.video_present_pending.load(Ordering::Relaxed)
    }

    /// F4: espelho de get_video_queue_depth() para a fila de áudio — antes invisível de
    /// fora (só video_queue guardava o clone do Sender pra observabilidade).
    pub fn get_audio_queue_depth(&self) -> u32 {
        self.audio_queue
            .as_ref()
            .map(|s| s.len() as u32)
            .unwrap_or(0)
    }

    /// "Buffer estilo YouTube" — segundos de vídeo já enfileirados à frente
    /// do ponteiro de reprodução real (relógio mestre do `SyncManager`), a
    /// mesma grandeza que o `buffer_gate` usa internamente pra decidir
    /// quando parar de ler. Exposto pra alimentar o indicador visual
    /// (`secondaryProgress` do `SeekBar`, ver `VRControlsPresentation.kt`) —
    /// 0.0 antes do primeiro `load_at()` ou logo após um seek, até o
    /// primeiro pacote pousar.
    pub fn get_buffered_ahead_sec(&self) -> f32 {
        media_logic::buffer_gate::buffered_seconds(
            f64::from_bits(self.last_enqueued_video_dts_bits.load(Ordering::Relaxed)),
            self.sync_manager.get_master_clock(),
        ) as f32
    }

    /// F4: contador de erros de decode (ver HwDecoder::decode_packet) — por sessão, 0 antes
    /// do primeiro load_at().
    pub fn get_decode_error_count(&self) -> u64 {
        self.decode_errors
            .as_ref()
            .map(|c| c.load(Ordering::Relaxed))
            .unwrap_or(0)
    }

    /// F4: contador de pacotes corrompidos descartados pelo demuxer (ver Demuxer::read_packet)
    /// — por sessão, 0 antes do primeiro load_at().
    pub fn get_demux_corrupt_packet_count(&self) -> u64 {
        self.demux_corrupt_packets
            .as_ref()
            .map(|c| c.load(Ordering::Relaxed))
            .unwrap_or(0)
    }

    /// Debug (docs/DEBUGGING.md) — bytes recebidos da rede pelo
    /// PrefetchReader da fonte atual, soma cumulativa. 0 para arquivo local
    /// ou `http://` puro (sem PrefetchReader envolvido). O C++ amostra isto
    /// ao longo do tempo e calcula MB/s, mesmo padrao de decFps.
    pub fn get_network_bytes_read(&self) -> u64 {
        self.network_stats
            .as_ref()
            .map(|s| s.bytes_fetched.load(Ordering::Relaxed))
            .unwrap_or(0)
    }

    /// Debug (docs/DEBUGGING.md) — duracao do ULTIMO fetch de bloco completo
    /// do PrefetchReader, em ms. Diferencia throughput ESTAVEL (todo bloco de
    /// 12MB leva ~o mesmo tempo) de throughput em MEDIA baixa por causa de
    /// stalls/retries pontuais (alguns blocos rapidos, outros muito lentos) —
    /// ver docs/NETWORK-IO-PERFORMANCE.md.
    pub fn get_network_last_block_fetch_ms(&self) -> f32 {
        self.network_stats
            .as_ref()
            .map(|s| s.last_fetch_us.load(Ordering::Relaxed) as f32 / 1000.0)
            .unwrap_or(0.0)
    }

    /// Debug (docs/DEBUGGING.md) — quantos blocos foram buscados no total
    /// (sucesso ou erro) e quantos desses foram descartados por um seek real
    /// antes de serem consumidos. Alto `discarded` relativo a `fetched`
    /// durante playback estavel (nao logo apos abrir o arquivo) indica
    /// acesso menos sequencial do que o esperado.
    pub fn get_network_blocks_fetched(&self) -> u64 {
        self.network_stats
            .as_ref()
            .map(|s| s.blocks_fetched.load(Ordering::Relaxed))
            .unwrap_or(0)
    }

    pub fn get_network_blocks_discarded(&self) -> u64 {
        self.network_stats
            .as_ref()
            .map(|s| s.blocks_discarded.load(Ordering::Relaxed))
            .unwrap_or(0)
    }

    /// F4: falhas de fetch do PrefetchReader (io::Error do RangeSource) — antes so logadas.
    pub fn get_network_fetch_failures(&self) -> u64 {
        self.network_stats
            .as_ref()
            .map(|s| s.fetch_failures.load(Ordering::Relaxed))
            .unwrap_or(0)
    }

    /// F4: blocos especulativos consecutivos desde o ultimo seek nao-sequencial — alto = leitura
    /// sequencial confirmada, 0 = acabou de sofrer um seek (ver PrefetchReader::sequential_streak).
    pub fn get_network_sequential_streak(&self) -> u32 {
        self.network_stats
            .as_ref()
            .map(|s| s.sequential_streak.load(Ordering::Relaxed))
            .unwrap_or(0)
    }

    /// F4: 1 se o read-ahead especulativo esta suspenso por throttle termico (T14.1/T14.2), 0
    /// caso contrario ou antes do primeiro load_at().
    pub fn get_network_throttled(&self) -> u32 {
        self.network_stats
            .as_ref()
            .map(|s| s.throttled.load(Ordering::Relaxed))
            .unwrap_or(0)
    }

    // Duracao do ultimo seek concluido (pedido -> pre-roll terminou), em ms. 0 antes do primeiro.
    pub fn get_last_seek_latency_ms(&self) -> u32 {
        self.seek_latency_ms.load(Ordering::Relaxed)
    }

    /// F4: fases do load_at() — ver comentario no campo. Todos 0 antes do primeiro load_at().
    pub fn get_load_phase_demux_open_ms(&self) -> u32 {
        self.load_phase_demux_open_ms.load(Ordering::Relaxed)
    }

    pub fn get_load_phase_decoder_ready_ms(&self) -> u32 {
        self.load_phase_decoder_ready_ms.load(Ordering::Relaxed)
    }

    pub fn get_load_phase_audio_ready_ms(&self) -> u32 {
        self.load_phase_audio_ready_ms.load(Ordering::Relaxed)
    }

    // Drift A/V (master_clock - video_pts) do ultimo frame decodificado, em ms.
    pub fn get_last_av_drift_ms(&self) -> f32 {
        self.av_drift_ms.load(Ordering::Relaxed) as f32
    }

    pub fn toggle_play_pause(&mut self) {
        let currently_playing = self
            .session
            .as_ref()
            .map(|s| s.is_playing())
            .unwrap_or(false);
        let new_state = !currently_playing;
        self.set_playing(new_state);

        crate::log_info!(
            "{}",
            if new_state {
                "Resumed playback"
            } else {
                "Paused playback"
            }
        );
    }

    /// Para a geracao atual de threads e espera (join) elas
    /// terminarem de verdade antes de retornar — garante que um
    /// load_at() subsequente (ex: seek()) nunca rode concorrentemente
    /// com threads de uma geracao anterior.
    pub fn stop(&mut self) {
        if let Some(session) = self.session.take() {
            session.stop_and_join();
        }
        self.sync_manager.pause();

        let mut audio_output = self.audio_output.lock().unwrap();
        if let Some(mut output) = audio_output.take() {
            let _ = output.stop();
        }

        if let Ok(mut tex) = self.texture_output.lock() {
            tex.clear();
        }
        self.duration = 0.0;
        self.current_path = None;
        self.auto_paused = false;
    }

    pub fn get_progress(&self) -> (f64, f64) {
        (self.sync_manager.get_master_clock(), self.duration)
    }

    pub fn detected_screen_mode(&self) -> u32 {
        self.detected_screen_mode
    }

    /// T-HDR: transfer characteristic do video atual (PQ/HLG/SDR, ver
    /// media_logic::color) — consumida pelo C++ (bridge) pra escolher o
    /// tonemap Vulkan certo. SDR antes do primeiro load_at().
    pub fn hdr_transfer(&self) -> media_logic::color::TransferFunction {
        self.hdr_transfer
    }

    pub fn set_subtitle_track(&mut self, track: i32) {
        self.selected_subtitle_track = track;
        if track < 0 || (track as usize) >= self.available_subtitle_tracks.len() {
            self.subtitle_entries = None;
            self.ass_subtitle = None;
            self.pgs_subtitles = None;
        } else {
            self.load_subtitle_track(track as usize);
        }
    }

    pub fn get_subtitle_track(&self) -> i32 {
        self.selected_subtitle_track
    }

    pub fn set_subtitle_offset_ms(&mut self, offset_ms: i64) {
        self.subtitle_offset_ms = offset_ms;
    }

    pub fn get_subtitle_offset_ms(&self) -> i64 {
        self.subtitle_offset_ms
    }

    pub fn get_subtitle_track_count(&self) -> usize {
        self.available_subtitle_tracks.len()
    }

    pub fn get_subtitle_track_info(
        &self,
        index: usize,
    ) -> Option<&crate::subtitle_loader::SubtitleTrackInfo> {
        self.available_subtitle_tracks.get(index)
    }

    pub fn load_external_subtitle(&mut self, path: &str) -> Result<u32, String> {
        let loaded = crate::subtitle_loader::load_subtitle_from_path(path)?;
        let count = match &loaded {
            crate::subtitle_loader::LoadedSubtitle::Text(entries) => entries.len() as u32,
            crate::subtitle_loader::LoadedSubtitle::Ass(ass) => ass.events.len() as u32,
            crate::subtitle_loader::LoadedSubtitle::Pgs(pgs) => pgs.len() as u32,
        };
        self.apply_loaded_subtitle(loaded);
        let idx = self.available_subtitle_tracks.len();
        let file_name = std::path::Path::new(path)
            .file_name()
            .map(|f| f.to_string_lossy().to_string())
            .unwrap_or_else(|| "External".into());
        let lang = media_logic::track_info::parse_subtitle_file_suffix(&file_name)
            .map(|info| info.tag)
            .unwrap_or_default();
        self.available_subtitle_tracks
            .push(crate::subtitle_loader::SubtitleTrackInfo {
                title: file_name,
                language: lang,
                is_external: true,
                source_path: Some(path.to_string()),
                stream_index: None,
            });
        self.selected_subtitle_track = idx as i32;
        Ok(count)
    }

    pub fn set_preferred_subtitle_language(&mut self, lang: &str) {
        let lang = lang.trim();
        self.preferred_subtitle_language = if lang.is_empty() {
            None
        } else {
            Some(lang.to_string())
        };
    }

    fn apply_loaded_subtitle(&mut self, loaded: crate::subtitle_loader::LoadedSubtitle) {
        match loaded {
            crate::subtitle_loader::LoadedSubtitle::Text(entries) => {
                self.subtitle_entries = Some(entries);
                self.ass_subtitle = None;
                self.pgs_subtitles = None;
            }
            crate::subtitle_loader::LoadedSubtitle::Ass(ass) => {
                self.subtitle_entries = Some(ass.to_subtitle_entries());
                self.ass_subtitle = Some(ass);
                self.pgs_subtitles = None;
            }
            crate::subtitle_loader::LoadedSubtitle::Pgs(pgs) => {
                self.subtitle_entries = None;
                self.ass_subtitle = None;
                self.pgs_subtitles = Some(pgs);
            }
        }
    }

    fn load_subtitle_track(&mut self, idx: usize) {
        let (is_external, source_path, stream_index) = match self.available_subtitle_tracks.get(idx)
        {
            Some(t) => (t.is_external, t.source_path.clone(), t.stream_index),
            None => return,
        };

        if is_external {
            let Some(path) = source_path else { return };
            match crate::subtitle_loader::load_subtitle_from_path(&path) {
                Ok(loaded) => self.apply_loaded_subtitle(loaded),
                Err(e) => {
                    crate::log_info!("load_subtitle_track: faixa externa falhou: {e}");
                    self.subtitle_entries = None;
                    self.ass_subtitle = None;
                    self.pgs_subtitles = None;
                }
            }
        } else if let (Some(stream_index), Some(path)) = (stream_index, self.current_path.clone()) {
            match crate::subtitle_loader::load_embedded_subtitle(&path, stream_index) {
                Ok(loaded) => self.apply_loaded_subtitle(loaded),
                Err(e) => {
                    crate::log_info!("load_subtitle_track: faixa embutida falhou: {e}");
                    self.subtitle_entries = None;
                    self.ass_subtitle = None;
                    self.pgs_subtitles = None;
                }
            }
        }
    }

    pub fn get_active_subtitle_text(&self) -> Option<String> {
        let entries = self.subtitle_entries.as_ref()?;
        let current_pts_sec = self.sync_manager.get_master_clock();
        let current_pts_ms = (current_pts_sec * 1000.0) as i64;
        media_logic::subtitle::find_active_cue(entries, current_pts_ms, self.subtitle_offset_ms)
            .map(|c| c.text.clone())
    }

    pub fn get_active_pgs(&self) -> Option<&media_logic::subtitle_pgs::PgsSubtitle> {
        let pgs = self.pgs_subtitles.as_ref()?;
        let current_pts_sec = self.sync_manager.get_master_clock();
        let current_pts_ms = (current_pts_sec * 1000.0) as i64;
        media_logic::subtitle_pgs::find_active_pgs(pgs, current_pts_ms, self.subtitle_offset_ms)
    }

    pub fn get_active_ass_event(
        &self,
    ) -> Option<(
        &media_logic::subtitle_ass::AssEvent,
        &media_logic::subtitle_ass::AssScriptInfo,
    )> {
        let ass = self.ass_subtitle.as_ref()?;
        let current_pts_sec = self.sync_manager.get_master_clock();
        let current_pts_ms = (current_pts_sec * 1000.0) as i64;
        let event = media_logic::subtitle_ass::find_active_ass_event(
            ass,
            current_pts_ms,
            self.subtitle_offset_ms,
        )?;
        Some((event, &ass.script_info))
    }
}
