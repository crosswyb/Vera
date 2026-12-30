"""Encode and merge captured meeting audio locally via macOS Core Audio + vDSP."""

from contextlib import ExitStack
import ctypes as C
from functools import lru_cache
import math
import os
from pathlib import Path
import stat
import struct
import subprocess
import tempfile
from typing import NamedTuple


class AudioCodecError(RuntimeError):
    def __init__(self, message: str, *, code: str = "codec_error"):
        super().__init__(message)
        self.code = code


class _Track(NamedTuple):
    rate: float
    channels: int
    frames: int


def _run(args, timeout, *, pass_fds=()):
    try:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                                check=True, timeout=timeout, pass_fds=pass_fds)
    except (OSError, subprocess.SubprocessError) as exc:
        raise AudioCodecError(f"{Path(args[0]).name} failed: {exc}", code="subprocess_failed") from exc
    return result.stdout


class _PacketTableInfo(C.Structure):  # AudioFilePacketTableInfo
    _fields_ = [
        ('valid_frames', C.c_int64),
        ('priming_frames', C.c_int32),
        ('remainder_frames', C.c_int32),
    ]


class _StreamFormat(C.Structure):  # AudioStreamBasicDescription
    _fields_ = [('rate', C.c_double)] + [(name, C.c_uint32) for name in
                ('format', 'flags', 'packet_bytes', 'packet_frames', 'frame_bytes', 'channels', 'bits', 'reserved')]


class _AudioBuffer(C.Structure):
    _fields_ = [('channels', C.c_uint32), ('size', C.c_uint32), ('data', C.c_void_p)]


class _BufferList(C.Structure):
    _fields_ = [('count', C.c_uint32), ('buffer', _AudioBuffer)]


def _bind(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = result, args
    return fn


def _fcc(code: bytes) -> int:
    return int.from_bytes(code, 'big')


@lru_cache(maxsize=1)
def _core_audio_api():
    u32, ptr = C.c_uint32, C.c_void_p
    cf = C.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
    audio = C.CDLL('/System/Library/Frameworks/AudioToolbox.framework/AudioToolbox')
    return {
        'new_url': _bind(cf, 'CFURLCreateFromFileSystemRepresentation', ptr, ptr, C.c_char_p, C.c_long, C.c_ubyte),
        'release': _bind(cf, 'CFRelease', None, ptr),
        'af_open': _bind(audio, 'AudioFileOpenURL', C.c_int32, ptr, C.c_int8, u32, C.POINTER(ptr)),
        'af_get_prop': _bind(audio, 'AudioFileGetProperty', C.c_int32, ptr, u32, C.POINTER(u32), ptr),
        'af_close': _bind(audio, 'AudioFileClose', C.c_int32, ptr),
        'open': _bind(audio, 'ExtAudioFileOpenURL', C.c_int32, ptr, C.POINTER(ptr)),
        'set_prop': _bind(audio, 'ExtAudioFileSetProperty', C.c_int32, ptr, u32, u32, ptr),
        'read': _bind(audio, 'ExtAudioFileRead', C.c_int32, ptr, C.POINTER(u32), C.POINTER(_BufferList)),
        'dispose': _bind(audio, 'ExtAudioFileDispose', C.c_int32, ptr),
    }


def _track(path, container, codec):
    path = Path(path)
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise AudioCodecError(f'Invalid {container} audio: {exc}', code='invalid_audio_track') from exc
    api = _core_audio_api()
    raw_path = os.fsencode(path)
    url = api['new_url'](None, raw_path, len(raw_path), 0)
    if not url:
        raise AudioCodecError(f'Invalid {container} audio: could not create file URL', code='invalid_audio_track')
    handle = C.c_void_p()
    try:
        status = api['af_open'](url, 1, 0, C.byref(handle))  # kAudioFileReadPermission = 1
    finally:
        api['release'](url)
    if status:
        raise AudioCodecError(f'Invalid {container} audio: OSStatus {status}', code='invalid_audio_track')
    try:
        def _prop(prop_id: bytes, buf):
            prop_size = C.c_uint32(C.sizeof(buf))
            return api['af_get_prop'](handle, _fcc(prop_id), C.byref(prop_size), C.byref(buf))

        file_fmt = C.c_uint32()
        data_fmt = _StreamFormat()
        data_offset = C.c_int64()
        audio_bytes = C.c_uint64()
        if (
            _prop(b'ffmt', file_fmt)
            or _prop(b'dfmt', data_fmt)
            or _prop(b'doff', data_offset)
            or _prop(b'bcnt', audio_bytes)
        ):
            raise ValueError('missing audio metadata')
        actual_container = file_fmt.value.to_bytes(4, 'big').decode('ascii', errors='replace').strip()
        if actual_container != container:
            raise ValueError('unexpected container')
        # AudioFile defaults to track zero. An M4A with additional tracks must
        # never authorize deletion of the capture, even if track zero matches.
        # Single-stream CAF files do not support the AudioTrackCount property.
        if container == 'm4af':
            track_count = C.c_uint32()
            if _prop(b'atct', track_count) or track_count.value != 1:
                raise ValueError('unexpected audio track count')
        actual_codec = data_fmt.format.to_bytes(4, 'big').decode('ascii', errors='replace').strip()
        if actual_codec != codec:
            raise ValueError('unexpected audio codec')
        if data_offset.value < 0 or audio_bytes.value < 1 or data_offset.value + audio_bytes.value > size:
            raise ValueError('missing audio payload')
        pti = _PacketTableInfo()
        if _prop(b'pnfo', pti) == 0:
            frames = int(pti.valid_frames)
        elif codec == 'lpcm':
            packet_count = C.c_uint64()
            if _prop(b'pcnt', packet_count) != 0:
                raise ValueError('missing frame count')
            frames = int(packet_count.value * data_fmt.packet_frames)
        else:
            raise ValueError('missing packet table info')
        result = _Track(float(data_fmt.rate), int(data_fmt.channels), frames)
        if not math.isfinite(result.rate) or result.rate <= 0 or not 1 <= result.channels <= 8 or result.frames < 1:
            raise ValueError('invalid audio format or empty track')
        return result
    except (ValueError, TypeError) as exc:
        raise AudioCodecError(f'Invalid {container} audio: {exc}', code='invalid_audio_track') from exc
    finally:
        api['af_close'](handle)


@lru_cache(maxsize=1)
def _vdsp_api():
    flt_p, c_long, c_ulong, i32_p = C.POINTER(C.c_float), C.c_long, C.c_ulong, C.POINTER(C.c_int32)
    accel = C.CDLL('/System/Library/Frameworks/Accelerate.framework/Accelerate')
    api = {
        'rmsqv': _bind(accel, 'vDSP_rmsqv', None, flt_p, c_long, flt_p, c_ulong),
        'vsmul': _bind(accel, 'vDSP_vsmul', None, flt_p, c_long, flt_p, flt_p, c_long, c_ulong),
        'vadd': _bind(accel, 'vDSP_vadd', None, flt_p, c_long, flt_p, c_long, flt_p, c_long, c_ulong),
        'vsadd': _bind(accel, 'vDSP_vsadd', None, flt_p, c_long, flt_p, flt_p, c_long, c_ulong),
        'vsma': _bind(accel, 'vDSP_vsma', None, flt_p, c_long, flt_p, flt_p, c_long, flt_p, c_long, c_ulong),
        'vabs': _bind(accel, 'vDSP_vabs', None, flt_p, c_long, flt_p, c_long, c_ulong),
        'vthr': _bind(accel, 'vDSP_vthr', None, flt_p, c_long, flt_p, flt_p, c_long, c_ulong),
        'maxmgv': _bind(accel, 'vDSP_maxmgv', None, flt_p, c_long, flt_p, c_ulong),
        'vclip': _bind(accel, 'vDSP_vclip', None, flt_p, c_long, flt_p, flt_p, flt_p, c_long, c_ulong),
        'vfix16': _bind(accel, 'vDSP_vfix16', None, flt_p, c_long, C.POINTER(C.c_int16), c_long, c_ulong),
    }
    try:
        api['vvtanhf'] = _bind(accel, 'vvtanhf', None, flt_p, flt_p, i32_p)
        api['vvcopysignf'] = _bind(accel, 'vvcopysignf', None, flt_p, flt_p, flt_p, i32_p)
    except AttributeError:
        pass
    return api


def _open_audio_reader(api, stack: ExitStack, path: Path, client_format: _StreamFormat, action: str):
    raw_path = os.fsencode(path)
    url = api['new_url'](None, raw_path, len(raw_path), 0)
    if not url:
        raise AudioCodecError(f'Core Audio could not open {action} path', code='core_audio_open_failed')
    handle = C.c_void_p()
    try:
        status = api['open'](url, C.byref(handle))
    finally:
        api['release'](url)
    if status:
        raise AudioCodecError(f'Core Audio could not open {action} (OSStatus {status})', code='core_audio_open_failed')
    stack.callback(api['dispose'], handle)
    status = api['set_prop'](handle, int.from_bytes(b'cfmt', 'big'), C.sizeof(client_format), C.byref(client_format))
    if status:
        raise AudioCodecError(f'Core Audio could not configure {action} format (OSStatus {status})', code='core_audio_open_failed')
    return handle


def _check_decoded(path, track):
    """Read every frame via AudioToolbox in bounded memory; no second PCM file."""
    api = _core_audio_api()
    frame_bytes = track.channels * 2
    # Native endian, signed and packed interleaved Int16 (flags 4 | 8).
    pcm = _StreamFormat(track.rate, int.from_bytes(b'lpcm', 'big'), 12, frame_bytes, 1,
                        frame_bytes, track.channels, 16, 0)
    with ExitStack() as stack:
        handle = _open_audio_reader(api, stack, path, pcm, 'AAC')
        block = C.create_string_buffer(16384 * frame_bytes)
        buffers = _BufferList(1, _AudioBuffer(track.channels, len(block), C.addressof(block)))
        total = 0
        while True:
            count = C.c_uint32(16384)
            buffers.buffer.size = len(block)
            status = api['read'](handle, C.byref(count), C.byref(buffers))
            if status:
                raise AudioCodecError(f'Core Audio could not decode AAC (OSStatus {status})', code='aac_decode_failed')
            total += count.value
            if total > track.frames or (count.value and buffers.buffer.size != count.value * frame_bytes):
                raise AudioCodecError('AAC decoder returned inconsistent PCM data', code='aac_decode_failed')
            if not count.value:
                break
        if total != track.frames:
            raise AudioCodecError(f'AAC decoded {total} of {track.frames} source frames', code='frame_count_mismatch')


def _identity(path):
    s = path.lstat()
    if not stat.S_ISREG(s.st_mode):
        raise AudioCodecError('Capture is not a regular file', code='not_regular_file')
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns


def verify_interrupted_caf(path):
    track = _track(path, 'caff', 'lpcm')
    _check_decoded(path, track)
    return track


def verify_caf_archive(src, encoded, *, source=None):
    source = source if source is not None else _track(src, 'caff', 'lpcm')
    if _track(encoded, 'm4af', 'aac') != source:
        raise AudioCodecError('AAC sample rate, channel count or valid frame count changed', code='track_metadata_mismatch')
    _check_decoded(encoded, source)
    return source


def encode_caf(src: Path, dest: Path) -> _Track:
    """Publish verified AAC at dest without replacement. Both paths remain on success.

    All scratch is private and beneath dest.parent. Pass a new target even on
    retries; an existing file is never treated as proof that encoding succeeded.
    """
    src, dest = Path(src).absolute(), Path(dest).absolute()
    if os.path.lexists(dest):
        raise FileExistsError(dest)
    identity = _identity(src)
    source = _track(src, 'caff', 'lpcm')
    with tempfile.TemporaryDirectory(prefix='.encode-', dir=dest.parent) as temporary:
        encoded = Path(temporary) / 'track.m4a'
        _run(['/usr/bin/afconvert', '-f', 'm4af', '-d', f'aac@{source.rate:g}', '-b',
              str(64000 * source.channels), '-s', '0', src, encoded],
             timeout=max(120, source.frames / source.rate * 2 + 60))
        verified = verify_caf_archive(src, encoded, source=source)
        with encoded.open('rb') as checked:
            os.fchmod(checked.fileno(), 0o600)
            os.fsync(checked.fileno())
        if _identity(src) != identity:
            raise AudioCodecError('Source changed during encoding', code='source_changed')
        os.link(encoded, dest)  # Atomic no-replace, even if a rival publisher just won.
        return verified


def _float_ptr(buf, offset=0):
    return C.cast(C.addressof(buf) + offset * 4, C.POINTER(C.c_float))


_LIM_ZERO = C.c_float(0.0)
_LIM_THRESH = C.c_float(0.85)
_LIM_NEG_THRESH = C.c_float(-0.85)
_LIM_HEADROOM = C.c_float(0.14)
_LIM_INV_HEADROOM = C.c_float(1.0 / 0.14)


def _soft_limit_slice(vdsp, buf, offset, count, peak_out, scratch=None):
    src = _float_ptr(buf, offset)
    vdsp['maxmgv'](src, 1, C.byref(peak_out), count)
    if peak_out.value > 0.85:
        if 'vvtanhf' in vdsp and 'vvcopysignf' in vdsp and count > 0:
            if scratch is None or len(scratch[0]) < count:
                abs_buf = (C.c_float * count)()
                lin_buf = (C.c_float * count)()
                exc_buf = (C.c_float * count)()
            else:
                abs_buf, lin_buf, exc_buf = scratch
            p_abs = _float_ptr(abs_buf)
            p_lin = _float_ptr(lin_buf)
            p_exc = _float_ptr(exc_buf)
            n_i32 = C.c_int32(count)
            vdsp['vabs'](src, 1, p_abs, 1, count)
            vdsp['vclip'](p_abs, 1, C.byref(_LIM_ZERO), C.byref(_LIM_THRESH), p_lin, 1, count)
            vdsp['vsadd'](p_abs, 1, C.byref(_LIM_NEG_THRESH), p_exc, 1, count)
            vdsp['vthr'](p_exc, 1, C.byref(_LIM_ZERO), p_exc, 1, count)
            vdsp['vsmul'](p_exc, 1, C.byref(_LIM_INV_HEADROOM), p_exc, 1, count)
            vdsp['vvtanhf'](p_exc, p_exc, C.byref(n_i32))
            vdsp['vsma'](p_exc, 1, C.byref(_LIM_HEADROOM), p_lin, 1, p_abs, 1, count)
            vdsp['vvcopysignf'](p_lin, p_abs, src, C.byref(n_i32))
            C.memmove(src, p_lin, count * 4)
            return
        for idx in range(offset, offset + count):
            val = buf[idx]
            aval = abs(val)
            if aval > 0.85:
                buf[idx] = math.copysign(0.85 + 0.14 * math.tanh((aval - 0.85) / 0.14), val)


def _mix_to_int16_caf(epoch_groups, temp_caf: Path, sample_rate: int, epoch_gap_seconds: float) -> int:
    api = _core_audio_api()
    vdsp = _vdsp_api()
    chunk_frames = 16384
    subframe_frames = 960  # 20ms @ 48kHz
    gap_frames = max(0, int(round(epoch_gap_seconds * sample_rate)))

    # Native endian, packed Float32 mono (flags 1 | 8 = 9).
    float_mono = _StreamFormat(float(sample_rate), int.from_bytes(b'lpcm', 'big'), 9, 4, 1, 4, 1, 32, 0)
    sys_buf = (C.c_float * chunk_frames)()
    mic_buf = (C.c_float * chunk_frames)()
    mix_buf = (C.c_float * chunk_frames)()
    lim_scratch = ((C.c_float * chunk_frames)(), (C.c_float * chunk_frames)(), (C.c_float * chunk_frames)())
    out_i16 = (C.c_int16 * chunk_frames)()
    rms_out = C.c_float()
    peak_out = C.c_float()
    gain_scalar = C.c_float()
    clip_low = C.c_float(-1.0)
    clip_high = C.c_float(1.0)
    scale_i16 = C.c_float(32767.0)

    def aligned_reader(handle, intervals):
        gaps = iter((round(a * sample_rate / 1000), round(b * sample_rate / 1000)) for a, b in intervals)
        gap = next(gaps, None)
        position = 0

        def read_chunk(buf):
            nonlocal position, gap
            written = 0
            while written < chunk_frames:
                while gap and position >= gap[1]:
                    gap = next(gaps, None)
                target = C.addressof(buf) + written * 4
                size = chunk_frames - written
                if gap and position >= gap[0]:
                    size = min(size, gap[1] - position)
                    C.memset(target, 0, size * 4)
                else:
                    if gap:
                        size = min(size, gap[0] - position)
                    count = C.c_uint32(size)
                    blist = _BufferList(1, _AudioBuffer(1, size * 4, target))
                    status = api['read'](handle, C.byref(count), C.byref(blist))
                    if status:
                        raise AudioCodecError(f'Core Audio could not decode track (OSStatus {status})')
                    size = count.value
                    if not size:
                        # The closing time is rounded to milliseconds.
                        if gap and 0 < gap[0] - position <= sample_rate // 1000:
                            size = min(gap[0] - position, chunk_frames - written)
                            C.memset(target, 0, size * 4)
                        else:
                            break
                position += size
                written += size
            return written
        return read_chunk

    def emit_int16(caf_fp, float_ptr, count):
        vdsp['vclip'](float_ptr, 1, C.byref(clip_low), C.byref(clip_high), float_ptr, 1, count)
        vdsp['vsmul'](float_ptr, 1, C.byref(scale_i16), float_ptr, 1, count)
        vdsp['vfix16'](float_ptr, 1, out_i16, 1, count)
        caf_fp.write(memoryview(out_i16)[:count])

    total_frames = 0
    with temp_caf.open('wb') as caf_fp:
        # CAF header + LEI16 mono desc + data chunk placeholder
        caf_fp.write(b'caff' + struct.pack('>HH', 1, 0))
        caf_fp.write(b'desc' + struct.pack('>q', 32))
        caf_fp.write(struct.pack('>d4sIIIII', float(sample_rate), b'lpcm', 2, 2, 1, 1, 16))
        data_size_pos = caf_fp.tell() + 4
        caf_fp.write(b'data' + struct.pack('>qI', 0, 0))

        for index, tracks in enumerate(epoch_groups):
            if index > 0 and gap_frames > 0:
                zero_chunk = b'\x00\x00' * min(gap_frames, chunk_frames)
                rem_gap = gap_frames
                while rem_gap > 0:
                    step = min(rem_gap, chunk_frames)
                    caf_fp.write(zero_chunk if step == len(zero_chunk) // 2 else b'\x00\x00' * step)
                    rem_gap -= step
                total_frames += gap_frames

            with ExitStack() as stack:
                sys_h = _open_audio_reader(api, stack, tracks['system'], float_mono, 'system audio') if 'system' in tracks else None
                mic_h = _open_audio_reader(api, stack, tracks['microphone'], float_mono, 'microphone audio') if 'microphone' in tracks else None
                if sys_h is None and mic_h is None:
                    raise AudioCodecError('No playable audio track in epoch')
                intervals = tracks.get('interruptions', {})
                read_system = aligned_reader(sys_h, intervals.get('system', ()))
                read_mic = aligned_reader(mic_h, intervals.get('microphone', ()))

                if sys_h is not None and mic_h is not None:
                    mic_gain = 1.0
                    while True:
                        n_sys = read_system(sys_buf)
                        n_mic = read_mic(mic_buf)
                        n = max(n_sys, n_mic)
                        if n == 0:
                            break
                        if n_sys < n:
                            C.memset(_float_ptr(sys_buf, n_sys), 0, (n - n_sys) * 4)
                        if n_mic < n:
                            C.memset(_float_ptr(mic_buf, n_mic), 0, (n - n_mic) * 4)

                        offset = 0
                        while offset < n:
                            sub_n = min(subframe_frames, n - offset)
                            sp = _float_ptr(sys_buf, offset)
                            mp = _float_ptr(mic_buf, offset)
                            xp = _float_ptr(mix_buf, offset)

                            vdsp['rmsqv'](sp, 1, C.byref(rms_out), sub_n)
                            sys_rms = rms_out.value
                            vdsp['rmsqv'](mp, 1, C.byref(rms_out), sub_n)
                            mic_rms = rms_out.value

                            # Gentle speaker-bleed attenuation when loudspeaker audio leaks into mic,
                            # while preserving full double-talk whenever mic energy is active.
                            target_gain = 0.15 if (sys_rms > 0.02 and mic_rms < sys_rms * 0.30) else 1.0
                            alpha = 0.35 if target_gain < mic_gain else 0.15
                            mic_gain += (target_gain - mic_gain) * alpha
                            if abs(mic_gain - 1.0) > 0.005:
                                gain_scalar.value = mic_gain
                                vdsp['vsmul'](mp, 1, C.byref(gain_scalar), mp, 1, sub_n)

                            vdsp['vadd'](sp, 1, mp, 1, xp, 1, sub_n)
                            offset += sub_n

                        _soft_limit_slice(vdsp, mix_buf, 0, n, peak_out, lim_scratch)
                        emit_int16(caf_fp, _float_ptr(mix_buf, 0), n)
                        total_frames += n
                else:
                    read_single = read_system if sys_h is not None else read_mic
                    while True:
                        n = read_single(mix_buf)
                        if n == 0:
                            break
                        _soft_limit_slice(vdsp, mix_buf, 0, n, peak_out, lim_scratch)
                        emit_int16(caf_fp, _float_ptr(mix_buf, 0), n)
                        total_frames += n

        if total_frames < 1:
            raise AudioCodecError('Merged audio produced zero frames')
        caf_fp.seek(data_size_pos)
        caf_fp.write(struct.pack('>q', 4 + total_frames * 2))
        caf_fp.flush()
    return total_frames


def merge_audio_tracks(epoch_groups, dest: Path, *, sample_rate: int = 48000, epoch_gap_seconds: float = 0.5) -> dict:
    """Stream-align, mix, and encode multi-track/multi-epoch audio into a verified M4A."""
    if not epoch_groups:
        raise AudioCodecError('No audio epochs supplied for merge')
    normalized_epochs = []
    for group in epoch_groups:
        tracks = group.get('tracks', group) if isinstance(group, dict) else group
        normalized = {}
        for source in ('system', 'microphone'):
            if source in tracks and tracks[source] is not None:
                normalized[source] = Path(tracks[source]).absolute()
        if not normalized:
            continue
        if isinstance(group, dict) and group.get('interruptions'):
            normalized['interruptions'] = group['interruptions']
        normalized_epochs.append(normalized)
    if not normalized_epochs:
        raise AudioCodecError('No playable tracks supplied for merge')

    dest = Path(dest).absolute()
    if os.path.lexists(dest):
        raise FileExistsError(dest)
    with tempfile.TemporaryDirectory(prefix='.merge-', dir=dest.parent) as temporary:
        temp_dir = Path(temporary)
        temp_caf = temp_dir / 'merged.caf'
        temp_m4a = temp_dir / 'merged.m4a'
        total_frames = _mix_to_int16_caf(normalized_epochs, temp_caf, sample_rate, epoch_gap_seconds)
        encode_caf(temp_caf, temp_m4a)
        os.link(temp_m4a, dest)
    return {
        'duration_ms': int(round(total_frames / sample_rate * 1000)),
        'bytes': dest.stat().st_size,
        'sample_rate': sample_rate,
        'frames': total_frames,
    }
