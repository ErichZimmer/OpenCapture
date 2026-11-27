"""Desktop-only helper for the capture host's native directory chooser."""

import json
import os
import sys
from pathlib import Path


def windows_directory(initial, title):
    """Use the Explorer Common Item Dialog in folder-selection mode."""
    import ctypes as ct
    from contextlib import ExitStack
    from ctypes import wintypes
    from uuid import UUID

    pointer = ct.c_void_p
    pointer_out = ct.POINTER(pointer)
    guid = ct.c_ubyte * 16

    def guid_bytes(value):
        return guid.from_buffer_copy(UUID(value).bytes_le)

    ole = ct.WinDLL("ole32")
    shell = ct.WinDLL("shell32")
    user = ct.WinDLL("user32", use_last_error=True)
    user.OpenInputDesktop.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    user.OpenInputDesktop.restype = wintypes.HANDLE
    user.CloseDesktop.argtypes = (wintypes.HANDLE,)
    desktop = user.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
    if not desktop:
        raise OSError("An interactive Windows desktop is unavailable.")
    user.CloseDesktop(desktop)
    user.GetForegroundWindow.argtypes = ()
    user.GetForegroundWindow.restype = wintypes.HWND
    user.GetWindowRect.argtypes = (wintypes.HWND, ct.POINTER(wintypes.RECT))
    user.CreateWindowExW.argtypes = (
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ct.c_int, ct.c_int, ct.c_int, ct.c_int, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, pointer,
    )
    user.CreateWindowExW.restype = wintypes.HWND
    user.DestroyWindow.argtypes = (wintypes.HWND,)

    foreground = user.GetForegroundWindow()
    bounds = wintypes.RECT()
    if foreground:
        user.GetWindowRect(foreground, ct.byref(bounds))

    def create_owner(parent, style):
        return user.CreateWindowExW(
            style, "STATIC", None, 0x80000000,  # WS_POPUP, hidden
            bounds.left, bounds.top, bounds.right - bounds.left, bounds.bottom - bounds.top,
            parent, None, None, None,
        )

    ole.CoInitializeEx.argtypes = (pointer, wintypes.DWORD)
    ole.CoCreateInstance.argtypes = (ct.POINTER(guid), pointer, wintypes.DWORD, ct.POINTER(guid), pointer_out)
    ole.CoTaskMemFree.argtypes = (pointer,)
    ole.CoTaskMemFree.restype = None
    ole.CoUninitialize.argtypes = ()
    ole.CoUninitialize.restype = None
    shell.SHCreateItemFromParsingName.argtypes = (wintypes.LPCWSTR, pointer, ct.POINTER(guid), pointer_out)

    def check(hresult):
        if hresult < 0:
            raise OSError(f"Windows folder picker returned HRESULT 0x{hresult & 0xffffffff:08x}.")

    def method(interface, index, *parameters):
        # IFileDialog and IShellItem inherit IUnknown. The first argument to each method is the interface itself.
        table = ct.cast(interface, ct.POINTER(ct.POINTER(pointer))).contents
        return ct.WINFUNCTYPE(ct.c_long, pointer, *parameters)(table[index])

    def release(interface):
        method(interface, 2)(interface)  # IUnknown::Release

    clsid = guid_bytes("dc1c5a9c-e88a-4dde-a5a1-60f82a20aef7")  # FileOpenDialog
    dialog_iid = guid_bytes("42f85136-db7e-439c-85f1-e4075d135fc8")  # IFileDialog
    item_iid = guid_bytes("43826d1e-e718-42ee-bc55-a1e261c37bfe")  # IShellItem
    with ExitStack() as resources:
        # A local owner keeps the dialog above the active window without leaving that window
        # disabled if Flask has to terminate the picker process.
        owner = create_owner(foreground, 0x80) if foreground else None  # WS_EX_TOOLWINDOW
        if not owner:
            owner = create_owner(None, 0x88)  # WS_EX_TOOLWINDOW | WS_EX_TOPMOST
        if not owner:
            raise ct.WinError(ct.get_last_error())
        resources.callback(user.DestroyWindow, owner)

        check(ole.CoInitializeEx(None, 2))  # COINIT_APARTMENTTHREADED
        resources.callback(ole.CoUninitialize)
        dialog = pointer()
        check(ole.CoCreateInstance(ct.byref(clsid), None, 1, ct.byref(dialog_iid), ct.byref(dialog)))
        resources.callback(release, dialog)
        options = wintypes.DWORD()
        check(method(dialog, 10, ct.POINTER(wintypes.DWORD))(dialog, ct.byref(options)))  # GetOptions
        # FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST | FOS_NOCHANGEDIR
        check(method(dialog, 9, wintypes.DWORD)(dialog, options.value | 0x20 | 0x40 | 0x800 | 0x8))
        folder = pointer()
        check(shell.SHCreateItemFromParsingName(initial, None, ct.byref(item_iid), ct.byref(folder)))
        resources.callback(release, folder)
        check(method(dialog, 12, pointer)(dialog, folder))  # SetFolder
        check(method(dialog, 17, wintypes.LPCWSTR)(dialog, title))  # SetTitle
        result = method(dialog, 3, wintypes.HWND)(dialog, owner)  # IModalWindow::Show
        if result & 0xffffffff == 0x800704c7:  # HRESULT_FROM_WIN32(ERROR_CANCELLED)
            return None
        check(result)
        selected = pointer()
        check(method(dialog, 20, pointer_out)(dialog, ct.byref(selected)))  # GetResult
        resources.callback(release, selected)
        name = pointer()
        # IShellItem::GetDisplayName(SIGDN_FILESYSPATH)
        check(method(selected, 5, ct.c_uint32, pointer_out)(selected, 0x80058000, ct.byref(name)))
        resources.callback(ole.CoTaskMemFree, name)
        return ct.wstring_at(name)


def tk_directory(initial, title):
    from tkinter import Tk, filedialog

    owner = Tk()
    owner.withdraw()
    try:
        owner.attributes("-topmost", True)
        owner.update_idletasks()
        path = filedialog.askdirectory(parent=owner, title=title, initialdir=initial, mustexist=True)
        return str(Path(path)) if path else None
    finally:
        owner.destroy()


if __name__ == "__main__":
    choose = windows_directory if os.name == "nt" else tk_directory
    print(json.dumps(choose(sys.argv[1], sys.argv[2])))
