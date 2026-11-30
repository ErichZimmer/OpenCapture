import json
import os
import sys
from pathlib import Path


def windows_picker(initial, title, select_file):
    import ctypes as ct
    from contextlib import ExitStack
    from ctypes import wintypes
    from uuid import UUID

    pointer = ct.c_void_p
    pointer_out = ct.POINTER(pointer)
    guid = ct.c_ubyte * 16

    def guid_bytes(value):
        return guid.from_buffer_copy(UUID(value).bytes_le)

    ole = ct.WinDLL('ole32')
    shell = ct.WinDLL('shell32')
    user = ct.WinDLL('user32', use_last_error=True)

    user.OpenInputDesktop.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    user.OpenInputDesktop.restype = wintypes.HANDLE
    user.CloseDesktop.argtypes = (wintypes.HANDLE,)
    desktop = user.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
    if not desktop:
        raise OSError('An interactive Windows desktop is unavailable.')

    user.CloseDesktop(desktop)

    user.GetForegroundWindow.argtypes = ()
    user.GetForegroundWindow.restype = wintypes.HWND
    user.GetWindowRect.argtypes = (wintypes.HWND, ct.POINTER(wintypes.RECT))
    user.CreateWindowExW.argtypes = (
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ct.c_int,
        ct.c_int,
        ct.c_int,
        ct.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        pointer,
    )
    user.CreateWindowExW.restype = wintypes.HWND
    user.DestroyWindow.argtypes = (wintypes.HWND,)

    foreground = user.GetForegroundWindow()
    bounds = wintypes.RECT()

    if foreground:
        user.GetWindowRect(foreground, ct.byref(bounds))

    ole.CoInitializeEx.argtypes = (pointer, wintypes.DWORD)
    ole.CoCreateInstance.argtypes = (
        ct.POINTER(guid),
        pointer,
        wintypes.DWORD,
        ct.POINTER(guid),
        pointer_out,
    )
    ole.CoTaskMemFree.argtypes = (pointer,)
    ole.CoTaskMemFree.restype = None
    ole.CoUninitialize.argtypes = ()
    ole.CoUninitialize.restype = None
    shell.SHCreateItemFromParsingName.argtypes = (
        wintypes.LPCWSTR,
        pointer,
        ct.POINTER(guid),
        pointer_out,
    )

    def check(hresult):
        if hresult < 0:
            code = hresult & 0xFFFFFFFF
            message = f'Windows picker returned HRESULT 0x{code:08x}.'
            raise OSError(message)

    def com_method(interface, index, *parameters):
        # The first COM argument is the interface pointer.
        table = ct.cast(interface, ct.POINTER(ct.POINTER(pointer))).contents
        prototype = ct.WINFUNCTYPE(ct.c_long, pointer, *parameters)

        return prototype(table[index])

    def release(interface):
        release_method = com_method(interface, 2)  # IUnknown::Release
        release_method(interface)

    clsid = guid_bytes('dc1c5a9c-e88a-4dde-a5a1-60f82a20aef7')  # FileOpenDialog
    dialog_iid = guid_bytes('42f85136-db7e-439c-85f1-e4075d135fc8')  # IFileDialog
    item_iid = guid_bytes('43826d1e-e718-42ee-bc55-a1e261c37bfe')  # IShellItem

    with ExitStack() as resources:
        check(ole.CoInitializeEx(None, 2))  # COINIT_APARTMENTTHREADED
        resources.callback(ole.CoUninitialize)

        dialog = pointer()
        created = ole.CoCreateInstance(
            ct.byref(clsid),
            None,
            1,  # CLSCTX_INPROC_SERVER
            ct.byref(dialog_iid),
            ct.byref(dialog),
        )
        check(created)
        resources.callback(release, dialog)

        options = wintypes.DWORD()
        get_options = com_method(dialog, 10, ct.POINTER(wintypes.DWORD))
        set_options = com_method(dialog, 9, wintypes.DWORD)

        check(get_options(dialog, ct.byref(options)))
        # FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST | FOS_NOCHANGEDIR
        common_options = options.value | 0x40 | 0x800 | 0x8
        selection_option = 0x1000 if select_file else 0x20  # File or folder must exist.
        check(set_options(dialog, common_options | selection_option))

        if select_file:
            class FileType(ct.Structure):
                _fields_ = [
                    ('name', wintypes.LPCWSTR),
                    ('pattern', wintypes.LPCWSTR),
                ]

            python_files = FileType('Python adapters (*.py)', '*.py')
            set_types = com_method(dialog, 4, wintypes.UINT, ct.POINTER(FileType))
            check(set_types(dialog, 1, ct.byref(python_files)))

        folder = pointer()
        parsed = shell.SHCreateItemFromParsingName(
            initial,
            None,
            ct.byref(item_iid),
            ct.byref(folder),
        )
        check(parsed)
        resources.callback(release, folder)

        set_folder = com_method(dialog, 12, pointer)
        set_title = com_method(dialog, 17, wintypes.LPCWSTR)
        check(set_folder(dialog, folder))
        check(set_title(dialog, title))

        # The dialog inherits the hidden owner's topmost position without sharing
        # an input queue with the foreground application.
        owner_ex_style = 0x88  # WS_EX_TOOLWINDOW | WS_EX_TOPMOST
        owner_style = 0x80000000  # WS_POPUP
        width = bounds.right - bounds.left
        height = bounds.bottom - bounds.top
        owner = user.CreateWindowExW(
            owner_ex_style,
            'STATIC',
            None,
            owner_style,
            bounds.left,
            bounds.top,
            width,
            height,
            None,
            None,
            None,
            None,
        )
        if not owner:
            raise ct.WinError(ct.get_last_error())

        resources.callback(user.DestroyWindow, owner)

        show = com_method(dialog, 3, wintypes.HWND)  # IModalWindow::Show
        result = show(dialog, owner)
        if result & 0xFFFFFFFF == 0x800704C7:  # HRESULT_FROM_WIN32(ERROR_CANCELLED)
            return None

        check(result)
        selected = pointer()
        get_result = com_method(dialog, 20, pointer_out)
        check(get_result(dialog, ct.byref(selected)))
        resources.callback(release, selected)

        name = pointer()
        get_display_name = com_method(selected, 5, ct.c_uint32, pointer_out)
        check(get_display_name(selected, 0x80058000, ct.byref(name)))  # SIGDN_FILESYSPATH
        resources.callback(ole.CoTaskMemFree, name)

        return ct.wstring_at(name)


def tk_picker(initial, title, select_file):
    from tkinter import Tk, filedialog

    owner = Tk()
    owner.withdraw()

    try:
        owner.attributes('-topmost', True)
        owner.update_idletasks()

        options = {'parent': owner, 'title': title, 'initialdir': initial}
        if select_file:
            path = filedialog.askopenfilename(
                **options,
                filetypes=[('Python adapters', '*.py')],
            )
        else:
            path = filedialog.askdirectory(**options, mustexist=True)

        return str(Path(path)) if path else None
    finally:
        owner.destroy()


if __name__ == '__main__':
    choose = windows_picker if os.name == 'nt' else tk_picker
    print(json.dumps(choose(sys.argv[1], sys.argv[2], len(sys.argv) > 3)))
