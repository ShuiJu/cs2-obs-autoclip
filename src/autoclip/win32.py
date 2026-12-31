"""Declare complete ctypes prototypes, including pointer-sized Win32 arguments."""


def bind(dll, name, result, *args):
    function = getattr(dll, name)
    function.argtypes = args
    function.restype = result
    return function
