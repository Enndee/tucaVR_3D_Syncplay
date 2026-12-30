"""Exercise GUI initialization without opening a window or starting a server."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import gui
from quest_audio_observer import observer_token_from_key


class Variable:
    def __init__(self, value=None):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class GuiDefaultsTest(unittest.TestCase):
    def test_http_bind_conflict_explains_existing_listener(self):
        error = OSError(10048, 'address already in use')
        message = gui._server_bind_error(
            error, resource='http', host='0.0.0.0', port=18775)
        self.assertIn('0.0.0.0:18775', message)
        self.assertIn('already listening there', message)
        self.assertIn('stop it before starting another instance', message)

    def test_discovery_bind_conflict_explains_shared_udp_port(self):
        error = OSError(10048, 'address already in use')
        message = gui._server_bind_error(error, resource='discovery')
        self.assertIn(f'UDP port {gui.DISCOVERY_PORT}', message)
        self.assertIn('machine-wide discovery port', message)
        self.assertIn('already-running server', message)

    def test_discovery_conflict_closes_new_http_listener_and_shows_guidance(self):
        app = MagicMock()
        app.server = None
        app.key = b'x' * 32
        app.lan = Variable(True)
        app.discover = Variable(True)
        app.no_code = Variable(True)
        app.audio = Variable(False)
        app.quest_audio = Variable(False)
        app.quest_audio_live = Variable(False)
        app.include_calibration = Variable(False)
        app.folders.get.return_value = ('C:/shared',)
        app.port = Variable('18776')
        app.preload_participants = Variable('2')
        app.calibration = Variable('')
        app.quest_audio_policy_file = Variable('')
        app.quest_endpoint = Variable('')
        app.quest_device_index = Variable('')
        app.auto_start_server = Variable(True)
        server = MagicMock()
        server.server_port = 18776
        with patch('gui.create_server', return_value=server), \
             patch('gui.DiscoveryResponder', side_effect=OSError(10048, 'address already in use')), \
             patch('gui.messagebox.showerror') as showerror, \
             patch('gui.threading.Thread') as thread:
            gui.App._start_server(app)
        server.server_close.assert_called_once_with()
        thread.assert_not_called()
        self.assertIn(f'UDP port {gui.DISCOVERY_PORT}', showerror.call_args.args[1])
        self.assertIn('another shared-server instance', showerror.call_args.args[1])

    def test_other_socket_errors_keep_the_original_detail(self):
        error = OSError(10049, 'requested address is not valid')
        self.assertEqual(gui._server_bind_error(error, resource='discovery'), str(error))

    def test_defaults_with_existing_disabled_calibration_and_no_autostart(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'config.json'
            config.write_text(json.dumps({'key': '01' * 32, 'roots': [],
                                          'include_calibration': False,
                                          'calibration': str(gui.DEFAULT_CALIBRATION)}))
            with patch.object(gui, 'CONFIG', config), \
                 patch.object(gui.tk.Tk, '__init__', return_value=None), \
                 patch.object(gui.tk.Tk, 'title'), patch.object(gui.tk.Tk, 'geometry'), \
                 patch.object(gui.tk.Tk, 'protocol'), \
                 patch.object(gui.tk, 'BooleanVar', Variable), \
                 patch.object(gui.tk, 'StringVar', Variable), \
                 patch.object(gui.tk, 'Listbox', return_value=MagicMock()), \
                 patch.object(gui.ttk, 'Label', return_value=MagicMock()) as labels, \
                 patch.object(gui.ttk, 'Frame', return_value=MagicMock()), \
                 patch.object(gui.ttk, 'Button', return_value=MagicMock()) as buttons, \
                 patch.object(gui.ttk, 'Entry', return_value=MagicMock()), \
                 patch.object(gui.ttk, 'Checkbutton', return_value=MagicMock()) as checkbuttons, \
                 patch.object(gui.ttk, 'Radiobutton', return_value=MagicMock()), \
                 patch.object(gui, 'local_ipv4_addresses', return_value=[]), \
                 patch.object(gui, 'create_server') as create_server:
                app = gui.App()
                self.assertTrue(app.lan.get())
                self.assertTrue(app.discover.get())
                self.assertFalse(app.include_calibration.get())
                self.assertTrue(app.no_code.get())
                self.assertFalse(app.audio.get())
                self.assertEqual(app.calibration.get(), str(gui.DEFAULT_CALIBRATION))
                self.assertEqual(app.preload_participants.get(), '2')
                self.assertFalse(app.quest_audio.get())
                self.assertFalse(app.quest_audio_live.get())
                self.assertFalse(app.auto_start_server.get())
                self.assertIsNone(app.server)
                self.assertEqual(app.status.get(), 'Stopped')
                self.assertEqual(app.code.get(), 'New pairing code')
                self.assertEqual(app.addresses.get(), '')
                visible_variables = {call.kwargs.get('textvariable') for call in labels.call_args_list}
                self.assertIn(app.status, visible_variables)
                self.assertIn(app.addresses, visible_variables)
                create_server.assert_not_called()
                button_texts = {call.kwargs.get('text') for call in buttons.call_args_list}
                self.assertEqual(button_texts, {'Add folder', 'Remove selected', 'Start', 'Stop'})
                check_texts = {call.kwargs.get('text') for call in checkbuttons.call_args_list}
                self.assertEqual(check_texts, {'Start server automatically'})

    def test_silent_receiver_starts_without_security_confirmation_and_saves_preferences(self):
        app = MagicMock()
        app.server = None
        app.discovery = None
        app.key = b'x' * 32
        app.lan = Variable(True)
        app.discover = Variable(False)
        app.no_code = Variable(True)
        app.audio = Variable(False)
        app.quest_audio = Variable(True)
        app.quest_audio_live = Variable(False)
        app.include_calibration = Variable(False)
        app.folders.get.return_value = ('C:/shared',)
        app.port = Variable('18775')
        app.preload_participants = Variable('2')
        app.addresses = Variable()
        app.status = Variable()
        app.calibration = Variable('')
        app.quest_audio_policy_file = Variable('')
        app.quest_endpoint = Variable('')
        app.quest_device_index = Variable('')
        app.auto_start_server = Variable(True)
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(gui, 'CONFIG', Path(directory) / 'config.json'), \
             patch('gui.create_server') as create_server, \
             patch('gui.threading.Thread') as thread, \
             patch.dict('os.environ', {'QUEST_AUDIO_OBSERVER_TOKEN': ''}), \
             patch('gui.local_ipv4_addresses', return_value=[]), \
             patch('gui.messagebox.askyesno', side_effect=AssertionError('unexpected confirmation')) as confirm, \
             patch('gui.messagebox.showinfo') as info, \
             patch('gui.messagebox.showwarning') as warning:
            create_server.return_value.server_port = 18775
            gui.App.start(app)
            saved = json.loads(gui.CONFIG.read_text(encoding='utf-8'))
        self.assertTrue(create_server.call_args.kwargs['allow_no_code'])
        self.assertTrue(create_server.call_args.kwargs['quest_audio_silent'])
        self.assertEqual(create_server.call_args.kwargs['quest_audio_observer_token'],
                         observer_token_from_key(b'x' * 32))
        self.assertFalse(create_server.call_args.kwargs['enable_audio'])
        self.assertEqual(saved['allow_no_code_join'], True)
        self.assertEqual(saved['quest_audio_silent'], True)
        self.assertEqual(saved['quest_audio_live_enabled'], False)
        self.assertEqual(saved['start_server_automatically_after_gui_launch'], True)
        self.assertTrue(create_server.call_args.kwargs['dynamic_roster'])
        self.assertIn('Clients: auto', app.status.get())
        self.assertIsNotNone(app.server)
        thread.assert_called_once()
        confirm.assert_not_called()
        info.assert_not_called()
        warning.assert_not_called()

    def test_forced_pc_audio_value_fails_before_server_creation(self):
        app = MagicMock()
        app.server = None
        app.audio.get.return_value = True
        with patch('gui.create_server') as create, patch('gui.messagebox.showerror') as error:
            gui.App.start(app)
        create.assert_not_called()
        self.assertIn('PC audio is disabled', error.call_args.args[1])
        self.assertIn('server not started', error.call_args.args[1])

    def test_server_uses_pairing_when_no_code_is_unchecked(self):
        app = MagicMock()
        app.server = None
        app.key = b'x' * 32
        app.lan = Variable(True)
        app.discover = Variable(False)
        app.no_code = Variable(False)
        app.audio = Variable(False)
        app.quest_audio = Variable(False)
        app.quest_audio_live = Variable(False)
        app.include_calibration = Variable(False)
        app.folders.get.return_value = ('C:/shared',)
        app.port = Variable('18775')
        app.preload_participants = Variable('2')
        app.addresses = Variable()
        app.status = Variable()
        app.calibration = Variable('')
        app.quest_audio_policy_file = Variable('')
        app.quest_endpoint = Variable('')
        app.quest_device_index = Variable('')
        app.auto_start_server = Variable(False)
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(gui, 'CONFIG', Path(directory) / 'config.json'), \
             patch('gui.create_server') as create_server, \
             patch('gui.threading.Thread') as thread, \
             patch('gui.local_ipv4_addresses', return_value=[]):
            create_server.return_value.server_port = 18775
            gui.App._start_server(app)
        self.assertFalse(create_server.call_args.kwargs['allow_no_code'])
        thread.assert_called_once()
        self.assertEqual(app.addresses.get(), 'LAN: port 18775')
        self.assertEqual(app.status.get(), 'Running · Audio: Streaming only · Clients: auto')
        self.assertTrue(create_server.call_args.kwargs['dynamic_roster'])
        self.assertIsNotNone(app.server)

    def test_pair_displays_temporary_code(self):
        app = MagicMock()
        app.server.state.new_code.return_value = '07'
        app.code = Variable('')
        gui.App.pair(app)
        self.assertEqual(app.code.get(), 'Pairing code: 07')

    def test_stop_clears_pairing_code_and_closes_server(self):
        app = MagicMock()
        app.discovery = None
        server = MagicMock()
        app.server = server
        app.code = Variable('Pairing code: 07')
        app.status = Variable()
        gui.App.stop(app)
        server.shutdown.assert_called_once_with()
        server.server_close.assert_called_once_with()
        self.assertIsNone(app.server)
        self.assertEqual(app.code.get(), 'New pairing code')
        self.assertEqual(app.status.get(), 'Stopped; paired clients revoked')

    def test_detect_endpoint_populates_fields_after_format_only_check(self):
        app = MagicMock()
        app.quest_endpoint = Variable('')
        app.quest_device_index = Variable('')
        candidate = {
            'name': 'AVR', 'device_index': 22,
            'endpoint_id': 'endpoint-id', 'channels': 6,
        }
        with patch('gui.list_six_channel_wasapi_endpoints', return_value=[candidate]) as detect, \
             patch('gui.messagebox.showinfo') as info:
            gui.App.detect_quest_endpoint(app)
        detect.assert_called_once_with()
        self.assertEqual(app.quest_endpoint.get(), 'endpoint-id')
        self.assertEqual(app.quest_device_index.get(), '22')
        self.assertIn('No sound was played', info.call_args.args[1])
        self.assertIn('AVR', info.call_args.args[1])

    def test_detect_endpoint_does_not_choose_when_multiple_candidates_exist(self):
        app = MagicMock()
        app.quest_endpoint = Variable('unchanged-id')
        app.quest_device_index = Variable('7')
        candidates = [
            {'name': 'AVR A', 'device_index': 2, 'endpoint_id': 'a'},
            {'name': 'AVR B', 'device_index': 3, 'endpoint_id': 'b'},
        ]
        with patch('gui.list_six_channel_wasapi_endpoints', return_value=candidates), \
             patch('gui.messagebox.showwarning') as warning:
            gui.App.detect_quest_endpoint(app)
        self.assertEqual(app.quest_endpoint.get(), 'unchanged-id')
        self.assertEqual(app.quest_device_index.get(), '7')
        self.assertIn('no fields were changed', warning.call_args.args[1])

    def test_detect_endpoint_without_candidates_keeps_fields_unchanged(self):
        app = MagicMock()
        app.quest_endpoint = Variable('unchanged-id')
        app.quest_device_index = Variable('7')
        with patch('gui.list_six_channel_wasapi_endpoints', return_value=[]), \
             patch('gui.messagebox.showinfo') as info:
            gui.App.detect_quest_endpoint(app)
        self.assertEqual(app.quest_endpoint.get(), 'unchanged-id')
        self.assertEqual(app.quest_device_index.get(), '7')
        self.assertIn('No endpoint was opened', info.call_args.args[1])

    def test_default_clip_is_root_file_entry(self):
        from server import Library
        self.assertTrue(gui.DEFAULT_CALIBRATION.is_file(), 'requested clip must be installed')
        entries = Library([], b'x' * 32, gui.DEFAULT_CALIBRATION).browse()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['name'], 'Audio_Video_Sync_Test.mp4')
        self.assertEqual(entries[0]['type'], 'file')
        self.assertRegex(entries[0]['id'], r'^[0-9a-f]{64}$')


class GuiRosterResetTest(unittest.TestCase):
    def setUp(self):
        from server import State
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / 'movie.mp4').write_bytes(b'film')
        self.state = State([self.root], b'x' * 32)
        folder = self.state.library.browse()[0]['id']
        self.item = self.state.library.browse(folder)[0]['id']
        self.app = MagicMock()
        self.app.server.state = self.state

    def tearDown(self):
        self.state.close()
        self.temp.cleanup()

    def test_reset_confirmed_clears_roster_and_blocks_play(self):
        self.state.tokens.update({'one', 'two'})
        selected = self.state.update({'media_id': self.item, 'preload_required': True})
        identity = self.state.library.identity(self.item)
        ready = dict(mode='ready', media_id=self.item, epoch=selected['preload_epoch'],
                     size=identity['size'], sha256=identity['sha256'])
        for token in ('one', 'two'):
            self.state.preload(token, ready)
            self.state.readiness(token, {'capability': 'seek_landing_v1'})
        barrier = self.state.update({'playing': True})['seek_barrier']
        ack = dict(capability='seek_landing_v1', **barrier, landed_pts_seconds=0)
        for token in ('one', 'two'):
            self.state.readiness(token, ack)
        self.assertTrue(self.state.snapshot()['playing'])
        with patch('gui.messagebox.askyesno', return_value=True) as confirm, \
             patch('gui.messagebox.showinfo') as info:
            gui.App.reset_preload_participants(self.app)
        self.assertIn('ALL', confirm.call_args.args[1])
        self.assertIn('paused', info.call_args.args[1])
        after = self.state.snapshot()
        self.assertFalse(after['playing'])
        self.assertFalse(after['preload_ready'])
        self.assertEqual(after['preload_epoch'], selected['preload_epoch'] + 1)
        self.assertFalse(self.state.update({'playing': True})['playing'])
        with self.assertRaisesRegex(RuntimeError, 'stale_preload'):
            self.state.preload('one', ready)

    def test_cancel_and_stale_confirmation_never_reset(self):
        selected = self.state.update({'media_id': self.item, 'preload_required': True})
        with patch('gui.messagebox.askyesno', return_value=False):
            gui.App.reset_preload_participants(self.app)
        self.assertEqual(self.state.snapshot()['preload_epoch'], selected['preload_epoch'])

        def concurrent_change(*args, **kwargs):
            self.state.update({'position': 1})
            return True
        with patch('gui.messagebox.askyesno', side_effect=concurrent_change), \
             patch('gui.messagebox.showerror') as error:
            gui.App.reset_preload_participants(self.app)
        self.assertIn('No reset was applied', error.call_args.args[1])
        self.assertEqual(self.state.snapshot()['preload_epoch'], selected['preload_epoch'])

    def test_unavailable_and_server_replaced_during_confirmation(self):
        self.app.server = None
        with patch('gui.messagebox.showinfo') as info, patch('gui.messagebox.askyesno') as confirm:
            gui.App.reset_preload_participants(self.app)
        confirm.assert_not_called()
        self.assertIn('Start', info.call_args.args[1])
        server = MagicMock(state=self.state)
        self.app.server = server
        with patch('gui.messagebox.showinfo') as info, patch('gui.messagebox.askyesno') as confirm:
            gui.App.reset_preload_participants(self.app)
        confirm.assert_not_called()
        self.assertIn('No preload session', info.call_args.args[1])
        self.state.update({'media_id': self.item, 'preload_required': True})
        def replace(*args, **kwargs):
            self.app.server = MagicMock()
            return True
        with patch('gui.messagebox.askyesno', side_effect=replace), patch('gui.messagebox.showerror') as error:
            gui.App.reset_preload_participants(self.app)
        self.assertIn('server changed', error.call_args.args[1])
        self.assertEqual(self.state.snapshot()['preload_epoch'], 1)


if __name__ == '__main__':
    unittest.main()
