"""Scratch: print reasons_lib sources for inspection (deleted before commit)."""

import inspect


def test_print_sources():
    import reasons_lib.api as rlib

    print("\n===== list_nodes =====")
    print(inspect.getsource(rlib.list_nodes))
    print("===== get_status =====")
    print(inspect.getsource(rlib.get_status))
    print("===== show_node =====")
    print(inspect.getsource(rlib.show_node))
    print("===== list_gated =====")
    print(inspect.getsource(rlib.list_gated))
