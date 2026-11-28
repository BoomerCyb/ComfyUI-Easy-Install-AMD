import argparse
import ctypes
from datetime import datetime
from pathlib import Path
import re
import shutil
import subprocess
import sys
import winreg

ROOT = Path(__file__).resolve().parent.parent


def gpu_registry():
    present, ghosts = [], []
    pci = r'SYSTEM\CurrentControlSet\Enum\PCI'
    try:
        devices_ctx = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, pci)
    except OSError:
        return []
    with devices_ctx as devices:
        for i in range(winreg.QueryInfoKey(devices)[0]):
            device = winreg.EnumKey(devices, i)
            if 'VEN_1002' not in device.upper():
                continue
            with winreg.OpenKey(devices, device) as instances:
                for j in range(winreg.QueryInfoKey(instances)[0]):
                    instance = winreg.EnumKey(instances, j)
                    with winreg.OpenKey(instances, instance) as key:
                        try:
                            driver = winreg.QueryValueEx(key, 'Driver')[0]
                            if not driver.lower().startswith('{4d36e968-e325-11ce-bfc1-08002be10318}'):
                                continue
                            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, 'SYSTEM\\CurrentControlSet\\Control\\Class\\' + driver) as cls:
                                name = winreg.QueryValueEx(cls, 'DriverDesc')[0]
                            entry = {'name': name, 'pnp_id': 'PCI\\' + device + '\\' + instance}
                            try:
                                with winreg.OpenKey(key, 'Control'):
                                    present.append(entry)
                            except OSError:
                                ghosts.append(entry)
                        except OSError:
                            continue
    return present or ghosts


def browser_version():
    import win32api
    for exe in ('chrome.exe', 'msedge.exe'):
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hive, 'SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\App Paths\\' + exe) as key:
                    path = winreg.QueryValue(key, None)
                info = win32api.GetFileVersionInfo(path, '\\')
                hi, lo = info['FileVersionMS'], info['FileVersionLS']
                return f'{hi >> 16}.{hi & 65535}.{lo >> 16}.{lo & 65535}'
            except (OSError, win32api.error):
                continue
    return '154.0.0.0'


def pagefile():
    import win32com.client
    import pythoncom
    pythoncom.CoInitialize()
    try:
        wmi = win32com.client.GetObject('winmgmts:')
        usage = list(wmi.ExecQuery('SELECT AllocatedBaseSize FROM Win32_PageFileUsage'))
        settings = list(wmi.ExecQuery('SELECT MaximumSize FROM Win32_PageFileSetting'))
        current = sum(int(p.AllocatedBaseSize) for p in usage)
        maximum = sum(int(p.MaximumSize) for p in settings)
        return f'{maximum} MB (current: {current} MB)' if maximum else f'Auto (current: {current} MB)'
    finally:
        pythoncom.CoUninitialize()


def models():
    import win32com.client
    folder = win32com.client.Dispatch('Shell.Application').BrowseForFolder(0, 'Select your existing MODELS folder', 0x51, 17)
    if folder is None:
        return 2
    path = Path(folder.Self.Path).resolve()
    yaml = ROOT / 'ComfyUI/extra_model_paths.yaml'
    if yaml.exists():
        shutil.copy2(yaml, yaml.with_name('extra_model_paths.' + datetime.now().strftime('%Y%m%d-%H%M%S') + '.bak'))
    # JSON string quoting is also valid YAML and handles Windows path characters.
    import json
    lines = ['comfyui:', '    base_path: ' + json.dumps(str(path)), '    is_default: true']
    for child in sorted(path.iterdir()):
        if child.is_dir():
            lines.append('    ' + json.dumps(child.name.lower()) + ': ' + json.dumps(child.name))
    yaml.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print('Models linked:', path)


def _rewrite_start_flag(flag_regex, new_flag, busy_msg):
    if comfyui_running():
        print(busy_msg)
        raise SystemExit(3)
    paths = sorted(ROOT.glob('Start ComfyUI*.bat'))
    updated = {}
    for path in paths:
        text = path.read_bytes().decode('utf-8')  # bytes: keep the CRLF line endings cmd.exe needs
        text = re.sub(flag_regex, '', text)
        text = re.sub(r'(?m)^(.*python_embeded\\python\.exe.*(?:amd\\runtime|ComfyUI\\main)\.py[^\r\n]*)',
                      lambda m: m[1] + ' ' + new_flag, text)
        updated[path] = text
    originals = {path: path.read_bytes() for path in updated}
    try:
        for path, text in updated.items():
            temporary = path.with_name(path.name + '.tmp')
            temporary.write_bytes(text.encode('utf-8'))
            temporary.replace(path)
    except OSError:
        for path, data in originals.items():
            path.write_bytes(data)
        raise


def toggle():
    primary = ROOT / 'Start ComfyUI.bat'
    disable = '--disable-dynamic-vram' not in primary.read_text(encoding='utf-8')
    flag = '--disable-dynamic-vram' if disable else '--enable-dynamic-vram'
    _rewrite_start_flag(r'[ \t]+--(?:enable|disable)-dynamic-vram\b', flag,
                        'ComfyUI is running. Close it, then toggle Dynamic VRAM again.')
    print('Dynamic VRAM disabled' if disable else 'Dynamic VRAM enabled')
    print('Restart ComfyUI To Apply.')


def comfyui_running(root=ROOT):
    """True if ComfyUI from this installation's Python is running."""
    import psutil
    python_dir = (root / 'python_embeded').resolve()
    for process in psutil.process_iter(['exe', 'cmdline']):
        try:
            exe = process.info['exe']
            if not exe or not Path(exe).resolve().is_relative_to(python_dir):
                continue
            command = ' '.join(process.info['cmdline'] or [])
            if 'main.py' in command or 'runtime.py' in command:
                return True
        except (psutil.Error, OSError, ValueError):
            continue
    return False


def triton():
    primary = ROOT / 'Start ComfyUI.bat'
    current = primary.read_text(encoding='utf-8')
    enabled = '--enable-triton-backend' in current and '--disable-triton-backend' not in current
    flag = '--disable-triton-backend' if enabled else '--enable-triton-backend'
    _rewrite_start_flag(r'[ \t]+--(?:enable|disable)-triton-backend\b', flag,
                        'ComfyUI is running. Close it, then toggle Triton again.')
    print('Triton Backend Disabled' if enabled else 'Triton Backend Enabled')
    print('Restart ComfyUI To Apply. Triton Remains Installed For Custom Nodes.')


def gguf():
    import win32ui
    dialog = win32ui.CreateFileDialog(1, None, None, 0x1000, 'Model files|*.safetensors;*.pth;*.pt|All files|*.*||')
    if dialog.DoModal() != 1:
        return
    source = Path(dialog.GetPathName())
    choices = ['Q8_0', 'Q6_K', 'Q5_K_M', 'Q5_K_S', 'Q5_1', 'Q5_0', 'Q4_K_M', 'Q4_K_S', 'Q4_1', 'Q4_0', 'Q3_K_M', 'Q3_K_S', 'Q2_K']
    print('Quantization:', ', '.join(choices))
    method = input('Method [Q4_K_M]: ').strip().upper() or 'Q4_K_M'
    if method not in choices:
        raise ValueError('Invalid quantization method')
    tools = ROOT / 'ComfyUI/custom_nodes/ComfyUI-GGUF/tools'
    subprocess.run([sys.executable, str(tools / 'convert.py'), '--src', str(source)], check=True)
    intermediate = next((source.with_name(source.stem + '-' + dtype + '.gguf') for dtype in ('BF16', 'FP16')
                         if source.with_name(source.stem + '-' + dtype + '.gguf').exists()), None)
    if intermediate is None:
        raise RuntimeError('Converter did not produce a BF16/FP16 GGUF file')
    output = source.with_name(source.stem + '-' + method + '.gguf')
    subprocess.run([str(ROOT / 'Add-Ons/Tools/llama.cpp/llama-quantize.exe'), str(intermediate), str(output), method], check=True)
    if list(source.parent.glob('fix_5d_tensors_*.safetensors')):
        fixed = output.with_name(output.stem + '-fixed.gguf')
        subprocess.run([sys.executable, str(tools / 'fix_5d_tensors.py'), '--src', str(output), '--dst', str(fixed), '--overwrite'], check=True)
        fixed.replace(output)
    print('Created:', output)


def longpaths():
    if not ctypes.windll.shell32.IsUserAnAdmin():
        from ctypes import wintypes

        class SHELLEXECUTEINFOW(ctypes.Structure):
            _fields_ = [
                ('cbSize', wintypes.DWORD),
                ('fMask', wintypes.ULONG),
                ('hwnd', wintypes.HWND),
                ('lpVerb', wintypes.LPCWSTR),
                ('lpFile', wintypes.LPCWSTR),
                ('lpParameters', wintypes.LPCWSTR),
                ('lpDirectory', wintypes.LPCWSTR),
                ('nShow', ctypes.c_int),
                ('hInstApp', wintypes.HINSTANCE),
                ('lpIDList', ctypes.c_void_p),
                ('lpClass', wintypes.LPCWSTR),
                ('hkeyClass', wintypes.HKEY),
                ('dwHotKey', wintypes.DWORD),
                ('hIconOrMonitor', wintypes.HANDLE),
                ('hProcess', wintypes.HANDLE),
            ]

        sei = SHELLEXECUTEINFOW()
        sei.cbSize = ctypes.sizeof(sei)
        sei.fMask = 0x00000040  # SEE_MASK_NOCLOSEPROCESS
        sei.lpVerb = 'runas'
        sei.lpFile = sys.executable
        sei.lpParameters = subprocess.list2cmdline([str(Path(__file__).resolve()), 'longpaths'])
        sei.lpDirectory = str(ROOT)
        sei.nShow = 1
        if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei)) or not sei.hProcess:
            raise RuntimeError('Administrator access was declined or unavailable')
        try:
            ctypes.windll.kernel32.WaitForSingleObject(sei.hProcess, 0xFFFFFFFF)
            exit_code = wintypes.DWORD(1)
            ctypes.windll.kernel32.GetExitCodeProcess(sei.hProcess, ctypes.byref(exit_code))
            if exit_code.value != 0:
                raise RuntimeError(f'Elevated long-paths helper failed (exit code {exit_code.value})')
        finally:
            ctypes.windll.kernel32.CloseHandle(sei.hProcess)
        print('Long paths enabled. Restart Windows for all applications to see the change.')
        return
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\FileSystem', 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, 'LongPathsEnabled', 0, winreg.REG_DWORD, 1)
    print('Long paths enabled. Restart Windows for all applications to see the change.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['models', 'toggle', 'triton', 'gguf', 'longpaths'])
    action = parser.parse_args().action
    raise SystemExit(globals()[action]())
