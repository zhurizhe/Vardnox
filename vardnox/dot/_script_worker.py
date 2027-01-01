"""Trusted bootstrap copied into a read-only sandbox; executes exactly one file."""

import ctypes
import errno
import platform
import resource
import runpy
import sys


def main():
    if not sys.platform.startswith('linux'):
        raise RuntimeError('isolation_unavailable')
    timeout = int(sys.argv[2])
    for kind, limit in ((resource.RLIMIT_CPU, timeout + 1),
                        (resource.RLIMIT_FSIZE, 1024 * 1024),
                        (resource.RLIMIT_NOFILE, 32),
                        (resource.RLIMIT_CORE, 0)):
        resource.setrlimit(kind, (limit, limit))
    # Linux enforces the address-space limit independently of the parent poll.
    if sys.platform.startswith('linux'):
        resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024,) * 2)
        machine = platform.machine()
        if machine == 'x86_64':
            arch, denied = 0xc000003e, (56, 57, 58, 59, 109, 112, 322, 435)
        elif machine in ('aarch64', 'arm64'):
            arch, denied = 0xc00000b7, (154, 157, 220, 221, 281, 435)
        else:
            raise RuntimeError('isolation_unavailable')
        # Deny clone/fork/vfork, exec and changing process/session groups after
        # Python startup. The OS filter cannot be removed by the user script.
        class Filter(ctypes.Structure):
            _fields_ = [('code', ctypes.c_ushort), ('jt', ctypes.c_ubyte),
                        ('jf', ctypes.c_ubyte), ('k', ctypes.c_uint)]
        class Program(ctypes.Structure):
            _fields_ = [('len', ctypes.c_ushort), ('filter', ctypes.POINTER(Filter))]
        instructions = [(0x20, 0, 0, 4), (0x15, 1, 0, arch), (0x06, 0, 0, 0x80000000),
                        (0x20, 0, 0, 0), (0x35, 0, 1, 0x40000000), (0x06, 0, 0, 0x80000000)]
        for number in denied:
            instructions += [(0x15, 0, 1, number), (0x06, 0, 0, 0x00050000 | errno.EPERM)]
        instructions += [(0x06, 0, 0, 0x7fff0000)]
        filters = (Filter * len(instructions))(*(Filter(*i) for i in instructions))
        program = Program(len(filters), filters)
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(38, 1, 0, 0, 0) or libc.prctl(22, 2, ctypes.byref(program), 0, 0):
            raise RuntimeError('isolation_unavailable')
    runpy.run_path(sys.argv[1], run_name='__main__')


if __name__ == '__main__':
    main()
