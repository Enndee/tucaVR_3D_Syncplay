"""Read the Windows console-role render endpoint ID without opening audio."""
import ctypes as C
import sys
import uuid


def _guid(value):
    return (C.c_ubyte * 16).from_buffer_copy(uuid.UUID(value).bytes_le)


def portaudio_endpoint_id(sd, index):
    """Read the endpoint behind an index in sounddevice's exact PortAudio DLL."""
    if sys.platform != 'win32':
        raise OSError('WASAPI endpoint lookup unavailable')
    # Refuse an unsupported sounddevice loader or a second DLL instance.
    library = C.CDLL(sd._libname)
    address = int(sd._ffi.cast('uintptr_t', sd._ffi.addressof(sd._lib, 'Pa_GetVersion')))
    if C.cast(library.Pa_GetVersion, C.c_void_p).value != address:
        raise OSError('PortAudio library identity mismatch')
    pointer = C.c_void_p
    lookup = library.PaWasapi_GetIMMDevice
    lookup.argtypes = (C.c_int, C.POINTER(pointer))
    lookup.restype = C.c_int
    ole = C.WinDLL('ole32')
    ole.CoInitializeEx.argtypes = (pointer, C.c_uint32)
    ole.CoInitializeEx.restype = C.c_int32
    ole.CoUninitialize.argtypes, ole.CoUninitialize.restype = (), None
    ole.CoTaskMemFree.argtypes, ole.CoTaskMemFree.restype = (pointer,), None
    initialized = ole.CoInitializeEx(None, 0)
    if initialized < 0 and initialized & 0xffffffff != 0x80010106:
        raise OSError('COM initialization failed')
    endpoint, identity = pointer(), pointer()
    try:
        if lookup(index, C.byref(endpoint)) != 0 or not endpoint:
            raise OSError('PortAudio endpoint unavailable')
        # Borrowed IMMDevice: PortAudio owns the reference. Only free GetId's string.
        table = C.cast(endpoint, C.POINTER(C.POINTER(pointer))).contents
        get_id = C.WINFUNCTYPE(C.c_int32, pointer, C.POINTER(pointer))(table[5])
        if get_id(endpoint, C.byref(identity)) < 0 or not identity:
            raise OSError('PortAudio endpoint identity unavailable')
        return C.wstring_at(identity)
    finally:
        if identity:
            ole.CoTaskMemFree(identity)
        if initialized >= 0:
            ole.CoUninitialize()


def portaudio_index_for_endpoint_id(sd, endpoint_id, *, minimum_output_channels=6,
                                    endpoint_id_reader=portaudio_endpoint_id):
    """Resolve a stable Windows endpoint ID to its current WASAPI index.

    PortAudio device indices are enumeration positions, not persistent device
    identities. Resolve the configured endpoint ID at stream-open time instead
    of trusting an index saved by an earlier GUI enumeration. This operation
    only queries devices and endpoint IDs; it never opens an audio stream.
    """
    if not isinstance(endpoint_id, str) or not endpoint_id.strip():
        raise ValueError('explicit stable Windows endpoint ID required')
    if type(minimum_output_channels) is not int or minimum_output_channels < 1:
        raise ValueError('positive minimum output channel count required')
    if not callable(endpoint_id_reader):
        raise ValueError('endpoint identity reader required')

    hostapis = list(sd.query_hostapis())
    wasapi = [(index, host) for index, host in enumerate(hostapis)
              if host.get('name') == 'Windows WASAPI']
    if len(wasapi) != 1:
        raise RuntimeError('exactly one Windows WASAPI host API is required')
    host_index, host = wasapi[0]
    matches = []
    for index in host.get('devices', ()):
        device = sd.query_devices(index)
        channels = device.get('max_output_channels')
        if (device.get('hostapi') != host_index or type(channels) is not int or
                channels < minimum_output_channels):
            continue
        try:
            candidate_id = endpoint_id_reader(sd, index)
        except (OSError, RuntimeError, ValueError):
            # An unrelated inactive endpoint can fail identity lookup. The
            # requested ID still has to resolve uniquely below.
            continue
        if candidate_id == endpoint_id:
            matches.append(int(index))

    if len(matches) != 1:
        raise RuntimeError('configured Windows endpoint is unavailable or not unique')
    return matches[0]


def default_render_endpoint_id():
    """Return an opaque ID, or None when Windows has no default render endpoint."""
    if sys.platform != 'win32':
        raise OSError('Windows endpoint lookup unavailable')
    ole = C.WinDLL('ole32')
    pointer = C.c_void_p
    hresult = C.c_int32
    signatures = (
        ('CoInitializeEx', (pointer, C.c_uint32), hresult),
        ('CoUninitialize', (), None),
        ('CoCreateInstance', (pointer, pointer, C.c_uint32, pointer, C.POINTER(pointer)), hresult),
        ('CoTaskMemFree', (pointer,), None),
    )
    for name, args, result in signatures:
        method = getattr(ole, name)
        method.argtypes, method.restype = args, result

    def call(obj, slot, result, args, *values):
        table = C.cast(obj, C.POINTER(C.POINTER(pointer))).contents
        return C.WINFUNCTYPE(result, pointer, *args)(table[slot])(obj, *values)

    def check(status):
        if status < 0:
            raise OSError(f'Windows endpoint lookup failed (0x{status & 0xffffffff:08x})')

    initialized = ole.CoInitializeEx(None, 0)
    # RPC_E_CHANGED_MODE: reuse the calling thread's existing apartment.
    if initialized & 0xffffffff != 0x80010106:
        check(initialized)
    enumerator, endpoint, identity = pointer(), pointer(), pointer()
    try:
        clsid = _guid('BCDE0395-E52F-467C-8E3D-C4579291692E')
        iid = _guid('A95664D2-9614-4F35-A746-DE8DB63617E6')
        check(ole.CoCreateInstance(C.byref(clsid), None, 1, C.byref(iid), C.byref(enumerator)))
        # IMMDeviceEnumerator slot 4: GetDefaultAudioEndpoint(eRender, eConsole).
        status = call(enumerator, 4, hresult, (C.c_int, C.c_int, C.POINTER(pointer)),
                      0, 0, C.byref(endpoint))
        if status & 0xffffffff == 0x80070490:  # E_NOTFOUND
            return None
        check(status)
        # IMMDevice slot 5: GetId. The returned string is COM-allocated.
        check(call(endpoint, 5, hresult, (C.POINTER(pointer),), C.byref(identity)))
        if not identity:
            raise OSError('Windows returned no endpoint identity')
        return C.wstring_at(identity)
    finally:
        if identity:
            ole.CoTaskMemFree(identity)
        for obj in (endpoint, enumerator):
            if obj:
                call(obj, 2, C.c_uint32, ())  # IUnknown::Release
        if initialized >= 0:
            ole.CoUninitialize()
