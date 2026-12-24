"""
What is on which key: pywm tells only about the keycode and the symbol without any modifiers
"""
from __future__ import annotations

import ctypes


class _RuleNames(ctypes.Structure):
    _fields_ = [(n, ctypes.c_char_p) for n in ('rules', 'model', 'layout', 'variant', 'options')]


class Keymap:
    """
    Which text is typed: pywm tells only about the keys
    """
    def __init__(self, layout: str, variant: str, model: str, options: str) -> None:
        lib = ctypes.CDLL("libxkbcommon.so.0")
        for name, res, args in (
                ('xkb_context_new', ctypes.c_void_p, [ctypes.c_int]),
                ('xkb_keymap_new_from_names', ctypes.c_void_p, [ctypes.c_void_p, ctypes.POINTER(_RuleNames), ctypes.c_int]),
                ('xkb_state_new', ctypes.c_void_p, [ctypes.c_void_p]),
                ('xkb_state_update_mask', ctypes.c_int, [ctypes.c_void_p] + [ctypes.c_uint32] * 6),
                ('xkb_keymap_min_keycode', ctypes.c_uint32, [ctypes.c_void_p]),
                ('xkb_keymap_max_keycode', ctypes.c_uint32, [ctypes.c_void_p]),
                ('xkb_keymap_num_levels_for_key', ctypes.c_uint32, [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]),
                ('xkb_keymap_key_get_syms_by_level', ctypes.c_int,
                 [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.POINTER(ctypes.c_uint32))]),
                ('xkb_state_key_get_utf8', ctypes.c_int, [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_size_t])):
            f = getattr(lib, name)
            f.restype, f.argtypes = res, args
        self._lib = lib
        names = _RuleNames(None, *((x.encode() or None) for x in (model, layout, variant, options)))
        context = lib.xkb_context_new(0)
        self._keymap = keymap = lib.xkb_keymap_new_from_names(context, ctypes.byref(names), 0) if context else None
        self._state = lib.xkb_state_new(keymap) if keymap else None
        if not self._state:
            raise RuntimeError("Cannot create a keymap for %s %s" % (layout, variant))

    def get_text(self, keycode: int, modifiers: tuple[int, int, int, int]) -> str:
        self._lib.xkb_state_update_mask(self._state, modifiers[0], modifiers[1], modifiers[2], 0, 0, modifiers[3])
        buf = ctypes.create_string_buffer(64)
        self._lib.xkb_state_key_get_utf8(self._state, keycode + 8, buf, 64)
        return buf.value.decode('utf-8', 'ignore')

    def find_keys(self, wanted: set[int]) -> dict[int, list[int]]:
        """
        As XKeysymToKeycode does it: "1" is the key with a 1 on it, even if it needs shift - as it does with azerty.
        Returns those on each keycode (evdev)
        """
        lib, keymap = self._lib, self._keymap
        found: dict[int, tuple[int, int]] = {}
        syms = ctypes.POINTER(ctypes.c_uint32)()
        for code in range(lib.xkb_keymap_min_keycode(keymap), lib.xkb_keymap_max_keycode(keymap) + 1):
            for level in range(lib.xkb_keymap_num_levels_for_key(keymap, code, 0)):
                n = lib.xkb_keymap_key_get_syms_by_level(keymap, code, 0, level, ctypes.byref(syms))
                if n == 1 and syms[0] in wanted and (level, code) < found.get(syms[0], (1000, 0)):
                    found[syms[0]] = level, code
        res: dict[int, list[int]] = {}
        for sym, (_, code) in found.items():
            res.setdefault(code - 8, []).append(sym)
        return res
