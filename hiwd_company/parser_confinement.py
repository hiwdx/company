"""Enable a default-deny Linux syscall policy in the hosted parser child."""
import ctypes
import errno

# CPython has loaded the parser before activation; the child inherits only pipes.
REQUIRED = ('read write readv writev close fstat newfstatat lseek ioctl brk mmap munmap '
            'madvise mprotect mremap futex clock_gettime getpid gettid getrandom sched_yield '
            'rt_sigaction rt_sigprocmask rt_sigreturn sigaltstack exit exit_group').split()


def isolate():
    lib = ctypes.CDLL('libseccomp.so.2')
    lib.seccomp_init.argtypes = (ctypes.c_uint32,)
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = (ctypes.c_char_p,)
    lib.seccomp_rule_add.argtypes = (ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint)
    lib.seccomp_load.argtypes = (ctypes.c_void_p,)
    lib.seccomp_release.argtypes = (ctypes.c_void_p,)
    profile = lib.seccomp_init(0x00050000 | errno.EPERM)
    if not profile:
        raise RuntimeError('parser isolation unavailable')
    try:
        for name in REQUIRED:
            number = lib.seccomp_syscall_resolve_name(name.encode())
            if number >= 0 and lib.seccomp_rule_add(profile, 0x7FFF0000, number, 0):
                raise RuntimeError('parser isolation rule rejected')
        if lib.seccomp_load(profile):
            raise RuntimeError('parser isolation refused')
    finally:
        lib.seccomp_release(profile)
