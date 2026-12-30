"""Run with: python shared_server/gui.py. Configuration is local user data."""
import errno
import json
import os
from pathlib import Path
import secrets
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from server import create_server
from discovery import PORT as DISCOVERY_PORT, DiscoveryResponder, local_ipv4_addresses
from wasapi_live_endpoints import (
    list_six_channel_wasapi_endpoints,
    resolve_default_six_channel_wasapi_endpoint,
)
from quest_audio_observer import observer_token_from_key
from route_epoch_store import reserve_route_epoch_range


CONFIG = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'tucaVR-shared-server.json'
DEFAULT_CALIBRATION = Path(__file__).resolve().parent.parent / 'calibration' / 'Audio_Video_Sync_Test.mp4'


def _config_bool(config, name, default):
    value = config.get(name, default)
    if type(value) is not bool:
        raise ValueError(f'{name} must be a JSON boolean')
    return value


def _address_in_use(exc):
    return (getattr(exc, 'winerror', None) == 10048 or
            getattr(exc, 'errno', None) in (errno.EADDRINUSE, 10048))


def _server_bind_error(exc, *, resource, host=None, port=None):
    if not _address_in_use(exc):
        return str(exc)
    if resource == 'discovery':
        return (f'LAN discovery cannot bind UDP port {DISCOVERY_PORT}: another shared-server '
                'instance already owns this machine-wide discovery port. Use the already-running '
                'server, or stop it before starting another instance with discovery enabled.')
    return (f'The HTTP listener cannot bind {host}:{port} because that address is already in use. '
            'A shared-server instance is already listening there; use it or stop it before starting '
            'another instance.')


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title('tucaVR shared server')
        self.geometry('560x340')
        self.server = None
        self.discovery = None
        try:
            self.config_data = json.loads(CONFIG.read_text(encoding='utf-8'))
            self.key = bytes.fromhex(self.config_data['key'])
            if len(self.key) != 32:
                raise ValueError('bad key')
            self.start_server_automatically_after_gui_launch = _config_bool(
                self.config_data, 'start_server_automatically_after_gui_launch', False)
        except FileNotFoundError:
            self.key = secrets.token_bytes(32)
            self.config_data = {'roots': []}
            self.start_server_automatically_after_gui_launch = False
        except (ValueError, KeyError, json.JSONDecodeError) as exc:
            messagebox.showerror('Configuration error', str(exc))
            raise

        # Keep existing saved/default settings silently under the hood.
        self.include_calibration = tk.BooleanVar(
            value=_config_bool(self.config_data, 'include_calibration', False))
        self.calibration = tk.StringVar(
            value=self.config_data.get('calibration', str(DEFAULT_CALIBRATION)))
        self.lan = tk.BooleanVar(
            value=_config_bool(self.config_data, 'allow_lan', True))
        self.discover = tk.BooleanVar(
            value=_config_bool(self.config_data, 'enable_lan_discovery', True))
        self.no_code = tk.BooleanVar(
            value=_config_bool(self.config_data, 'allow_no_code_join', True))
        self.audio = tk.BooleanVar(
            value=_config_bool(self.config_data, 'pc_audio_enabled', False))
        self.quest_audio = tk.BooleanVar(
            value=_config_bool(self.config_data, 'quest_audio_silent', False))
        self.quest_audio_live = tk.BooleanVar(
            value=_config_bool(self.config_data, 'quest_audio_live_enabled', False))
        self.quest_audio_policy_file = tk.StringVar(
            value=self.config_data.get('quest_audio_policy_file', ''))
        self.quest_endpoint = tk.StringVar(
            value=self.config_data.get('quest_endpoint', ''))
        self.quest_device_index = tk.StringVar(
            value=str(self.config_data.get('quest_device_index', '')))
        self.host_audio_track_status = tk.StringVar(value='No stream selected')
        self.preload_participants = tk.StringVar(
            value=str(self.config_data.get('preload_participants', 2)))
        self.port = tk.StringVar(value=str(self.config_data.get('port', 18775)))
        self.code = tk.StringVar(value='New pairing code')

        # Minimal GUI: folders browser, auto-start checkbox, Start/Stop buttons.
        ttk.Label(self, text='Shared source folders').pack(anchor='w', padx=12, pady=(12, 4))
        list_frame = ttk.Frame(self)
        list_frame.pack(fill='both', expand=True, padx=12)
        self.folders = tk.Listbox(list_frame, height=6)
        self.folders.pack(side='left', fill='both', expand=True)
        folder_scroll = ttk.Scrollbar(list_frame, orient='vertical', command=self.folders.yview)
        self.folders.configure(yscrollcommand=folder_scroll.set)
        folder_scroll.pack(side='right', fill='y')
        for root in self.config_data.get('roots', []):
            self.folders.insert('end', root)

        folder_buttons = ttk.Frame(self)
        folder_buttons.pack(fill='x', padx=12, pady=(6, 10))
        ttk.Button(folder_buttons, text='Add folder', command=self.add_folder).pack(side='left')
        ttk.Button(folder_buttons, text='Remove selected', command=self.remove_folder).pack(side='left', padx=(6, 0))

        self.auto_start_server = tk.BooleanVar(
            value=self.start_server_automatically_after_gui_launch)
        ttk.Checkbutton(
            self, text='Start server automatically',
            variable=self.auto_start_server).pack(anchor='w', padx=12, pady=(0, 10))

        controls = ttk.Frame(self)
        controls.pack(fill='x', padx=12, pady=(0, 10))
        ttk.Button(controls, text='Start', command=self.start).pack(side='left')
        ttk.Button(controls, text='Stop', command=self.stop).pack(side='left', padx=(6, 0))

        self.status = tk.StringVar(value='Stopped')
        ttk.Label(self, textvariable=self.status).pack(anchor='w', padx=12)
        self.addresses = tk.StringVar(value='')
        ttk.Label(self, textvariable=self.addresses).pack(anchor='w', padx=12, pady=(2, 12))

        if self.start_server_automatically_after_gui_launch:
            self.after_idle(self.start)

    def start(self):
        if self.server:
            return
        try:
            App._start_server(self)
        except (ValueError, OSError) as exc:
            messagebox.showerror('Cannot start server', str(exc))

    def detect_quest_endpoint(self):
        """Select a unique six-channel WASAPI format candidate without opening it."""
        try:
            candidates = list_six_channel_wasapi_endpoints()
        except Exception as exc:
            messagebox.showerror('Cannot inspect WASAPI outputs', str(exc), parent=self)
            return
        if not candidates:
            messagebox.showinfo(
                'No 5.1 format candidate',
                'No Windows WASAPI output passed the 48 kHz float32 six-channel format check. '
                'No endpoint was opened.', parent=self)
            return
        if len(candidates) != 1:
            names = ', '.join(
                f"{item['name']} (index {item['device_index']})" for item in candidates)
            messagebox.showwarning(
                'Multiple 5.1 format candidates',
                'More than one output passed the format check: ' + names + '. '
                'Choose and verify the endpoint manually; no fields were changed.', parent=self)
            return
        candidate = candidates[0]
        self.quest_endpoint.set(candidate['endpoint_id'])
        self.quest_device_index.set(str(candidate['device_index']))
        messagebox.showinfo(
            '5.1 format candidate selected',
            f"{candidate['name']} (WASAPI index {candidate['device_index']}) accepted "
            '48 kHz float32 six-channel settings. No sound was played. Verify AVR input, '
            'physical channel mapping, and safe volume before enabling live output.', parent=self)

    def add_folder(self):
        folder = filedialog.askdirectory(parent=self)
        if folder and folder not in self.folders.get(0, 'end'):
            self.folders.insert('end', folder)

    def remove_folder(self):
        selection = self.folders.curselection()
        if selection:
            self.folders.delete(selection[0])

    def choose_calibration(self):
        path = filedialog.askopenfilename(parent=self)
        if path:
            self.calibration.set(path)

    def choose_quest_audio_policy(self):
        path = filedialog.askopenfilename(
            parent=self, title='Choose explicit live PCM policy',
            filetypes=(('JSON files', '*.json'), ('All files', '*.*')))
        if path:
            self.quest_audio_policy_file.set(path)

    def select_host_audio_track(self):
        server = self.server
        if server is None:
            messagebox.showinfo('Host audio stream', 'Start the shared server and select a movie first.', parent=self)
            return
        self.host_audio_track_status.set('Reading current media tracks...')
        threading.Thread(target=self._read_host_audio_tracks, args=(server,), daemon=True).start()

    def _read_host_audio_tracks(self, server):
        try:
            result = server.state.audio_tracks()
        except Exception as exc:
            self.after(0, lambda server=server, exc=exc: self._audio_track_error(server, exc))
            return
        self.after(0, lambda server=server, result=result: self._show_host_audio_tracks(server, result))

    def _audio_track_error(self, server, exc):
        if self.server is not server:
            return
        self.host_audio_track_status.set('Unavailable')
        messagebox.showerror('Host audio stream', str(exc), parent=self)

    @staticmethod
    def _audio_track_label(stream):
        return ' · '.join(str(value) for value in (
            f"Stream {stream['index']}", stream.get('codec_name') or 'unknown codec',
            stream.get('language') or 'language unknown',
            f"{stream['channels']} ch" if stream.get('channels') is not None else 'channel count unknown',
            stream.get('channel_layout') or 'layout unknown',
            f"{stream['sample_rate']} Hz" if stream.get('sample_rate') is not None else 'sample rate unknown',
            stream.get('title') or 'no title'))

    def _show_host_audio_tracks(self, server, result):
        if self.server is not server:
            return
        streams = result.get('streams')
        if not isinstance(streams, list) or not streams:
            self.host_audio_track_status.set('No audio streams')
            messagebox.showinfo('Host audio stream', 'The selected movie has no readable audio streams.', parent=self)
            return
        selected = result.get('selected_audio_stream')
        selected_profile = next((stream for stream in streams if stream.get('index') == selected), None)
        self.host_audio_track_status.set(
            self._audio_track_label(selected_profile) if selected_profile else 'No stream selected')

        dialog = tk.Toplevel(self)
        dialog.title('Select host audio stream')
        dialog.geometry('900x390')
        dialog.transient(self)
        ttk.Label(dialog, text='Choose the soundtrack for the server output. Selection pauses the session. '
                  'Live headset export requires AC-3, 48 kHz, six-channel 5.1(side).',
                  wraplength=860).pack(fill='x', padx=10, pady=8)
        columns = ('index', 'codec', 'language', 'channels', 'layout', 'sample_rate', 'title')
        tree = ttk.Treeview(dialog, columns=columns, show='headings', selectmode='browse')
        headings = {
            'index': ('Stream', 70), 'codec': ('Codec', 85), 'language': ('Language', 90),
            'channels': ('Channels', 75), 'layout': ('Layout', 110),
            'sample_rate': ('Rate (Hz)', 90), 'title': ('Title', 350),
        }
        for column, (heading, width) in headings.items():
            tree.heading(column, text=heading)
            tree.column(column, width=width, stretch=(column == 'title'))
        scrollbar = ttk.Scrollbar(dialog, orient='vertical', command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        tree.pack(side='left', fill='both', expand=True, padx=(10, 0), pady=4)
        scrollbar.pack(side='left', fill='y', pady=4)
        for stream in streams:
            tree.insert('', 'end', iid=str(stream['index']), values=(
                stream['index'], stream.get('codec_name') or '', stream.get('language') or '',
                stream.get('channels') if stream.get('channels') is not None else '',
                stream.get('channel_layout') or '',
                stream.get('sample_rate') if stream.get('sample_rate') is not None else '',
                stream.get('title') or ''))
        if selected is not None and str(selected) in tree.get_children(''):
            tree.selection_set(str(selected))
            tree.focus(str(selected))

        buttons = ttk.Frame(dialog)
        buttons.pack(side='bottom', fill='x', padx=10, pady=8)
        ttk.Button(buttons, text='Cancel', command=dialog.destroy).pack(side='right')

        def apply_selection():
            picked = tree.selection()
            if not picked:
                messagebox.showinfo('Select a stream', 'Choose one audio stream first.', parent=dialog)
                return
            try:
                stream_index = int(picked[0])
            except ValueError:
                return
            selection = {
                'media_id': result['media_id'],
                'media_generation': result['media_generation'],
                'expected_revision': result['revision'],
                'stream_index': stream_index,
            }
            dialog.destroy()
            self.host_audio_track_status.set(f'Selecting stream {stream_index}...')
            threading.Thread(target=self._apply_host_audio_track,
                             args=(server, selection), daemon=True).start()

        ttk.Button(buttons, text='Select stream', command=apply_selection).pack(side='right', padx=6)
        dialog.grab_set()

    def _apply_host_audio_track(self, server, selection):
        try:
            result = server.state.audio_tracks(selection)
        except Exception as exc:
            self.after(0, lambda server=server, exc=exc: self._audio_track_error(server, exc))
            return
        profile = result.get('selected_audio_profile') or {}
        message = self._audio_track_label(profile) if profile else f"Stream {result.get('selected_audio_stream')} selected"
        self.after(0, lambda server=server, message=message: self._audio_track_selected(server, message))

    def _audio_track_selected(self, server, message):
        if self.server is not server:
            return
        self.host_audio_track_status.set(message)
        messagebox.showinfo('Host audio stream selected',
                            message + '\n\nThe session is paused; connected headsets will apply the selected track on their next preload.',
                            parent=self)

    def _start_server(self):
        if self.server:
            return
        if self.discover.get() and not self.lan.get():
            raise ValueError('LAN discovery requires Allow LAN')
        if self.audio.get():
            raise ValueError('Shared-session PC audio is disabled; server not started')
        roots = list(self.folders.get(0, 'end'))
        live = None
        live_pipeline = None
        if self.quest_audio_live.get() and (self.audio.get() or self.quest_audio.get()):
            raise ValueError('Live Quest output requires both PC audio and silent Quest test off')
        detected_audio_label = 'Streaming only'
        if self.quest_audio_live.get():
            policy_path = self.quest_audio_policy_file.get().strip()
            candidate, reason = None, 'no_policy'
            try:
                candidate, reason = resolve_default_six_channel_wasapi_endpoint(
                    saved_endpoint_id=self.quest_endpoint.get().strip())
            except Exception:
                candidate, reason = None, 'enumeration_failed'
            if candidate is not None and policy_path:
                endpoint = candidate['endpoint_id']
                index = int(candidate['device_index'])
                self.quest_endpoint.set(endpoint)
                self.quest_device_index.set(str(index))
                try:
                    from live_audio_pipeline_config import load_ticketed_live_audio_pipeline
                except ImportError:
                    raise ValueError('Live PCM pipeline configuration is unavailable')
                live_pipeline = load_ticketed_live_audio_pipeline(
                    policy_path, endpoint_id=endpoint, device_index=index)
                live = dict(endpoint=endpoint, device_index=index, confirm_audible=True)
                detected_audio_label = f"{candidate['name']} (5.1, {reason})"
            elif candidate is None:
                detected_audio_label = 'No 5.1 output detected (Streaming mode only)'
            else:
                detected_audio_label = 'Live policy missing (Streaming mode only)'
        if self.quest_audio.get() and self.audio.get():
            raise ValueError('Disable PC audio before enabling the silent Quest test; receiver not started')
        calibration = self.calibration.get().strip() if self.include_calibration.get() else None
        if not roots and not calibration:
            raise ValueError('Add a folder or enable a calibration file')
        if self.include_calibration.get() and not calibration:
            raise ValueError('Choose a calibration file or disable calibration sharing')
        port = int(self.port.get())
        if self.preload_participants.get() not in ('1', '2'):
            raise ValueError('Preload participants must be 1 or 2')
        participants = int(self.preload_participants.get())
        if not 1 <= port <= 65535:
            raise ValueError('Port must be between 1 and 65535')
        host = '0.0.0.0' if self.lan.get() else '127.0.0.1'
        if self.discover.get() and not self.lan.get():
            raise ValueError('LAN discovery requires Allow LAN')
        if self.no_code.get() and not self.lan.get():
            raise ValueError('No-code join requires Allow LAN')
        observer = None
        if self.quest_audio.get():
            observer = os.environ.get('QUEST_AUDIO_OBSERVER_TOKEN') or observer_token_from_key(self.key)
        route_epoch_range = (reserve_route_epoch_range()
                             if self.quest_audio.get() or self.quest_audio_live.get() else None)
        calibration_store_path = CONFIG.with_name('tucaVR-shared-server-calibration.json')
        from streaming_avr_audio import StreamingAvrAudioPlayer
        streaming_audio = (
            StreamingAvrAudioPlayer(saved_endpoint_id=self.quest_endpoint.get().strip())
            if self.quest_audio_live.get() else None
        )
        try:
            server = create_server(host, port, roots, self.key, enable_audio=self.audio.get(), calibration_file=calibration, allow_no_code=self.no_code.get(), preload_participants=participants, audio_owner='pc' if self.audio.get() else 'none', quest_audio_silent=self.quest_audio.get(), quest_audio_observer_token=observer, quest_audio_live=live, _ticketed_live_pipeline=live_pipeline, _quest_audio_route_epoch_range=route_epoch_range, calibration_store_path=calibration_store_path, dynamic_roster=True, streaming_audio=streaming_audio)
        except OSError as exc:
            if _address_in_use(exc):
                raise ValueError(_server_bind_error(
                    exc, resource='http', host=host, port=port)) from exc
            raise
        discovery = None
        try:
            if self.discover.get():
                discovery = DiscoveryResponder(server.server_port)
        except (ValueError, OSError) as exc:
            server.server_close()
            if _address_in_use(exc):
                messagebox.showerror(
                    'Cannot start server',
                    _server_bind_error(exc, resource='discovery'), parent=self)
                return
            raise
        try:
            CONFIG.parent.mkdir(parents=True, exist_ok=True)
            CONFIG.write_text(json.dumps({
                'key': self.key.hex(),
                'roots': roots,
                'calibration': self.calibration.get(),
                'include_calibration': self.include_calibration.get(),
                'allow_lan': self.lan.get(),
                'enable_lan_discovery': self.discover.get(),
                'allow_no_code_join': self.no_code.get(),
                'pc_audio_enabled': self.audio.get(),
                'quest_audio_silent': self.quest_audio.get(),
                'quest_audio_live_enabled': self.quest_audio_live.get(),
                'quest_audio_policy_file': self.quest_audio_policy_file.get().strip(),
                'quest_endpoint': self.quest_endpoint.get().strip(),
                'quest_device_index': self.quest_device_index.get().strip(),
                'preload_participants': participants,
                'port': port,
                'start_server_automatically_after_gui_launch': self.auto_start_server.get(),
            }, indent=2), encoding='utf-8')
            if discovery:
                discovery.start()
        except (ValueError, OSError) as exc:
            if discovery:
                discovery.close()
            server.server_close()
            messagebox.showerror('Cannot start server', str(exc), parent=self)
            return
        self.server = server
        self.discovery = discovery
        threading.Thread(target=server.serve_forever, daemon=True).start()
        ips = local_ipv4_addresses()
        self.addresses.set('LAN: ' + (', '.join(f'http://{ip}:{port}' for ip in ips) if ips else f'port {port}'))
        self.status.set(f'Running · Audio: {detected_audio_label} · Clients: auto')

    def pair(self):
        if self.server:
            self.code.set('Pairing code: ' + self.server.state.new_code())

    def reset_preload_participants(self):
        server = self.server
        if server is None:
            messagebox.showinfo('Reset preload participants', 'Start the server first.', parent=self)
            return
        snapshot = server.state.snapshot()
        if not snapshot['preload_required']:
            messagebox.showinfo('Reset preload participants', 'No preload session is active.', parent=self)
            return
        if not messagebox.askyesno(
                'Reset preload participants',
                'Pause playback and clear ALL preload participants? All intended headsets must '
                'reenroll and report readiness. Playback will not resume automatically.\n\n'
                'Continue?', parent=self):
            return
        if self.server is not server:
            messagebox.showerror('Reset not applied', 'The server changed. Review the current session and try again.', parent=self)
            return
        try:
            server.state.reset_preload_roster({'epoch': snapshot['preload_epoch'],
                                               'expected_revision': snapshot['revision']})
        except RuntimeError:
            messagebox.showerror('Reset not applied',
                                 'The session changed or the server stopped. No reset was applied; '
                                 'playback may still be running. Review the current session and try again.', parent=self)
            return
        messagebox.showinfo('Preload participants reset',
                            'Playback is paused. All intended headsets must reenroll and report '
                            'readiness; request play again when ready.', parent=self)

    def stop(self):
        if self.discovery:
            self.discovery.close()
            self.discovery = None
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        self.code.set('New pairing code')
        self.status.set('Stopped; paired clients revoked')

    def close(self):
        self.stop()
        self.destroy()


if __name__ == '__main__':
    import multiprocessing
    multiprocessing.freeze_support()
    App().mainloop()
