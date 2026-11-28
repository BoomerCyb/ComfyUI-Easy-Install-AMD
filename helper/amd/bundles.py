"""Install AMD bundles and prepare complete Python environments for switching."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from runtime import architecture, rocm_env

NIGHTLY = 'https://nightly.repo.amd.com/rocm/whl-next/'
STABLE = 'https://stable.repo.amd.com/rocm/whl-next/'
LEGACY = 'https://rocm.nightlies.amd.com/v2-staging/{arch}-dcgpu/'
SAGE = 'https://github.com/patientx/sageattention-autotune/releases/download/qwen21fix/sageattention-2.2.0-py3-none-any.whl'
SAGE_RDNA4 = 'https://github.com/thehybrid1337/sageattention-rocm-gfx1201-win/releases/download/v2.2.0-rocm10.2-20260921/sageattention-2.2.0-cp312-cp312-win_amd64.whl'
BNB = 'https://github.com/0xDELUXA/bitsandbytes_win_rocm/releases/download/0.50.2.dev0-py3.12-rocm7.16-win_amd64_all/bitsandbytes-0.50.2.dev0-cp312-cp312-win_amd64.whl'
FLASH = 'https://github.com/0xDELUXA/flash-attention/releases/download/v2.8.4_win-rocm/flash_attn-2.8.4-py3-none-win_amd64.whl'
AITER = 'https://github.com/0xDELUXA/flash-attention/releases/download/v2.8.4_win-rocm/amd_aiter-0.0.0-py3-none-win_amd64.whl'
TRITON = 'triton-windows==3.7.0.post26'
ONNX_REQUIREMENTS = ('onnx==1.17.0', 'protobuf==4.25.8')


def pip(py, *args, constrained=True):
    env = os.environ.copy()
    options = []
    is_install = bool(args and args[0] == 'install')
    if not constrained:
        env.pop('PIP_CONSTRAINT', None)
        env.pop('UV_CONSTRAINT', None)
    else:
        cpath = env.get('PIP_CONSTRAINT', '')
        if cpath and ' ' in cpath:
            shortened = None
            if os.name == 'nt':
                import ctypes
                buf = ctypes.create_unicode_buffer(1024)
                if ctypes.windll.kernel32.GetShortPathNameW(cpath, buf, len(buf)) and ' ' not in buf.value:
                    shortened = buf.value
            if shortened:
                env['PIP_CONSTRAINT'] = env['UV_CONSTRAINT'] = shortened
            else:
                env.pop('PIP_CONSTRAINT', None)
                env.pop('UV_CONSTRAINT', None)
                if is_install:
                    options.extend(['-c', cpath])
    if is_install:
        # Install-only option: "pip uninstall" rejects it (no such option).
        options.append('--no-warn-script-location')
        # Embedded Python's ._pth ignores the temporary build environment's PYTHONPATH.
        options.append('--no-build-isolation')
        options.append('--only-binary=onnx,protobuf')
    subprocess.run([str(py), '-m', 'pip', *args, *options], env=env, check=True)


def package_specs(arch, versions=None):
    if arch == 'gfx1250':  # reachable through the EZI_GPU_ARCH override
        raise RuntimeError('Upstream currently has no working Windows packages for ' + arch)
    versions = versions or {}
    stable = versions.get('_channel') == 'stable'
    legacy = arch in ('gfx942', 'gfx950') and not stable
    specs = []
    for package in ('torch', 'torchvision', 'torchaudio'):
        name = package
        if not legacy and package != 'torchaudio':
            name += '[device-' + arch + ']'
        if versions.get(package):
            name += '==' + versions[package]
        specs.append(name)
    sdk = 'rocm[devel,libraries]' if legacy else 'rocm-sdk-devel'
    if versions.get('rocm'):
        sdk += '==' + versions['rocm']
    specs.append(sdk)
    specs.extend(versions.get('_pins', []))
    return specs, STABLE if stable else LEGACY.format(arch=arch) if legacy else NIGHTLY


def default_versions(arch):
    """Pinned versions for new installations: the preset marked "default".

    Architectures without a build in that preset keep the previous behaviour
    (latest nightly, or the legacy index for gfx942/gfx950).
    """
    presets = json.loads((Path(__file__).parent / 'bundle-presets.json').read_text(encoding='utf-8'))
    preset = next((p for p in presets if p.get('default')), None)
    if preset is None or arch in preset.get('unavailable_architectures', []):
        return {}
    print('Installing the default bundle:', preset['label'], flush=True)
    return dict(preset['versions'])


def install_gpu(py, arch, versions=None):
    specs, index = package_specs(arch, versions)
    pip(py, 'install', '--upgrade', '--only-binary=:all:', '--index-url',
        'https://pypi.org/simple', 'setuptools==81', 'wheel', 'packaging', constrained=False)
    subprocess.run([str(py), '-c', 'import setuptools.build_meta, wheel, packaging'], check=True)
    prerelease = [] if versions and versions.get('_channel') == 'stable' else ['--pre']
    pip(py, 'install', '--upgrade', *prerelease, '--index-url', index, *specs, constrained=False)
    subprocess.run([str(py), str(Path(__file__).parent / 'sdk.py'), 'init'], check=True)
    site = py.parent / 'Lib/site-packages'
    dll = site / '_rocm_sdk_core/bin/rocm_kpack.dll'
    target = site / '_rocm_sdk_devel/bin/rocm_kpack.dll'
    if dll.exists() and not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(dll, target)
    pip(py, 'install', '--no-deps', TRITON, constrained=False)
    subprocess.run([str(py), '-c', 'import triton; print("Triton:", triton.__version__)'], check=True)
    print('Core GPU bundle and Triton installed. SageAttention and FlashAttention are optional Add-ons.')


def disabled_pins(amd_dir):
    """Pins for packages moved aside by a toggle (amd/disabled-packages).

    Without them, a node requirement could pull a different build (for example
    CUDA bitsandbytes from PyPI) while the ROCm build is disabled.
    """
    pins = []
    for meta in sorted(Path(amd_dir).glob('disabled-packages/*/*.dist-info/METADATA')):
        fields = {}
        for line in meta.read_text(encoding='utf-8', errors='replace').splitlines():
            if not line.strip():
                break
            if ': ' in line:
                key, value = line.split(': ', 1)
                fields.setdefault(key, value.strip())
        if fields.get('Name') and fields.get('Version'):
            pins.append(fields['Name'] + '==' + fields['Version'])
    return pins


def constraints(py, path):
    code = (
        "import importlib.metadata as m; "
        "prefixes=('torch','rocm','amd-torch','triton','sageattention','bitsandbytes','flash','amd-aiter','aiter'); "
        "print(chr(10).join(d.metadata['Name']+'=='+d.version for d in m.distributions() "
        "if (d.metadata['Name'] or '').lower().replace('_','-').startswith(prefixes)))"
    )
    gpu_pins = subprocess.check_output([str(py), '-c', code], text=True).rstrip()
    path_dir = Path(path).parent
    amd_dir = path_dir if (path_dir / 'disabled-packages').is_dir() else Path(__file__).resolve().parent
    extra = '\n'.join(disabled_pins(amd_dir))
    path.write_text(gpu_pins + '\n' + (extra + '\n' if extra else '') + '\n'.join(ONNX_REQUIREMENTS)
                    + '\nalbumentations==2.0.8\nalbucore==0.0.24\n', encoding='utf-8')


def verify(py, root):
    probe = "import torch,json; assert torch.version.hip, 'This is not ROCm PyTorch'; assert torch.cuda.is_available(), 'AMD GPU is unavailable'; x=torch.ones(16,device='cuda'); assert x.sum().item()==16; print(json.dumps({'torch':torch.__version__,'hip':torch.version.hip,'gpu':torch.cuda.get_device_name(0)}))"
    env = rocm_env(root, py=py)
    result = subprocess.check_output([str(py), '-c', probe], env=env, text=True)
    return json.loads(result.strip().splitlines()[-1])


def receipt(py, arch, versions, root=None):
    specs, index = package_specs(arch, versions)
    return {'created': datetime.now().isoformat(), 'architecture': arch, 'index': index,
            'requested': specs, 'verified': verify(py, root or py.parent.parent),
            'packages': json.loads(subprocess.check_output([str(py), '-m', 'pip', 'list', '--format=json'], text=True))}


def prepare(root, versions):
    arch = architecture(root)
    package_specs(arch, versions)
    active = root / 'python_embeded'
    name = datetime.now().strftime('%Y%m%d-%H%M%S')
    candidate = root / 'bundles' / name
    if candidate.exists():
        raise RuntimeError('Bundle already exists; retry after a second')
    print('Preparing a separate bundle. Your active environment stays intact.', flush=True)
    shutil.copytree(active, candidate / 'python_embeded', ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    py = candidate / 'python_embeded/python.exe'
    # A copied embedded runtime must point to the shared ComfyUI and AMD helpers.
    (py.parent / 'python312._pth').write_text('python312.zip\n.\nLib\nLib/site-packages\n../../../ComfyUI\n../../../amd\n../../..\nimport site\n', encoding='ascii')
    installed = json.loads(subprocess.check_output([str(py), '-m', 'pip', 'list', '--format=json'], text=True))
    remove = [p['name'] for p in installed if p['name'].lower().replace('_', '-') in
              ('torch','torchvision','torchaudio') or p['name'].lower().replace('_', '-').startswith(
        ('rocm', 'amd-torch', 'triton', 'sageattention', 'bitsandbytes', 'flash-attn', 'amd-aiter', 'aiter'))]
    if remove:
        pip(py, 'uninstall', '-y', *remove)
    install_gpu(py, arch, versions)
    constraints(py, candidate / 'amd-constraints.txt')
    data = receipt(py, arch, versions, root=root)
    (candidate / 'bundle.json').write_text(json.dumps(data, indent=2), encoding='utf-8')
    (root / 'amd/pending-bundle.txt').write_text(name, encoding='ascii')
    print('Bundle verified and ready to activate:', name)


def select_preset(root, preset):
    arch = architecture(root)
    if preset.get('architecture',arch) != arch or arch in preset.get('unavailable_architectures', []):
        raise RuntimeError('This preset is not available for ' + arch)
    wanted = preset['versions']
    active_file = root / 'amd/active-bundle.json'
    candidates = [(active_file, None)] + [(path, path.parent.name) for path in
                  sorted((root/'bundles').glob('*/bundle.json'), reverse=True)]
    for path,name in candidates:
        if not path.is_file():
            continue
        data = json.loads(path.read_text(encoding='utf-8'))
        installed = {item['name'].lower().replace('_','-'):item['version'] for item in data.get('packages',[])}
        if data.get('architecture') == arch and all(installed.get(key)==wanted[key]
                                                  for key in ('torch','torchvision','torchaudio')) and installed.get('rocm-sdk-devel')==wanted['rocm']:
            if name is None:
                print('This preset is already active. Your custom-node environment is retained.')
            else:
                (root/'amd/pending-bundle.txt').write_text(name,encoding='ascii')
                print('Restoring the saved complete environment:',name)
            return
    print(preset['validation'])
    prepare(root,wanted)


def folder_size(path):
    return sum(f.stat().st_size for f in path.rglob('*') if f.is_file() and not f.is_symlink())


def delete_saved(root, saved):
    """List saved bundles with their sizes and delete the ones the user picks."""
    if not saved:
        print('No saved bundles.')
        return
    bundles_dir = (root / 'bundles').resolve()
    for i, bundle in enumerate(saved, 1):
        data = json.loads((bundle / 'bundle.json').read_text(encoding='utf-8'))
        torch = (data.get('verified') or {}).get('torch', '?')
        print(f'{i}. {bundle.name}  PyTorch {torch}  {folder_size(bundle) / 2**30:.1f} GB')
    choice = input('Bundles to delete, e.g. 1 3 (Enter cancels): ').replace(',', ' ').split()
    if not choice:
        return
    if not all(c.isdigit() and 1 <= int(c) <= len(saved) for c in choice):
        raise ValueError('Invalid selection')
    targets = [saved[int(c) - 1] for c in dict.fromkeys(choice)]
    if input(f'Permanently delete {len(targets)} saved bundle(s)? Type YES: ').strip() != 'YES':
        print('Nothing deleted.')
        return

    def writable(function, path, _):
        os.chmod(path, 0o666)
        function(path)
    for target in targets:
        if target.resolve().parent != bundles_dir:
            raise ValueError('Bundle path escapes this installation')
        shutil.rmtree(target, onexc=writable)
        print('Deleted', target.name)


def menu(root):
    saved = sorted((p for p in (root / 'bundles').glob('*') if (p / 'bundle.json').exists()), reverse=True)
    active_file = root / 'amd/active-bundle.json'
    if active_file.exists():
        data = json.loads(active_file.read_text(encoding='utf-8'))
        print('Active:', data.get('verified'), 'Architecture:', data.get('architecture'))
    arch = architecture(root)
    presets = [preset for preset in json.loads((Path(__file__).parent/'bundle-presets.json').read_text(encoding='utf-8'))
               if preset.get('architecture',arch)==arch and arch not in preset.get('unavailable_architectures',[])]
    print('\nComfyUI-Easy-Install-AMD / ROCm Bundle Manager\n')
    for i,preset in enumerate(presets,1):
        print(f'{i}. {preset["label"]}')
    print('\nV. Advanced Exact Nightly Versions')
    first_saved = len(presets)+1
    for i, bundle in enumerate(saved, first_saved):
        data = json.loads((bundle / 'bundle.json').read_text(encoding='utf-8'))
        print(f'{i}. Restore {bundle.name}: {data.get("verified")}')
    if saved:
        print('D. Delete saved bundles to free disk space')
    choice = input('Choose a bundle (Enter cancels): ').strip()
    if not choice:
        return
    if choice.upper() == 'D':
        delete_saved(root, saved)
    elif choice.upper() == 'V':
        print('Enter exact versions available for your GPU in the AMD index. Blank uses latest.')
        versions = {}
        for name in ('torch', 'torchvision', 'torchaudio', 'rocm'):
            value = input(name + ' version: ').strip()
            if value:
                if not re.fullmatch(r'[0-9][A-Za-z0-9.+_-]*', value):
                    raise ValueError('Invalid version')
                versions[name] = value
        prepare(root, versions)
    elif choice.isdigit() and 1 <= int(choice) <= len(presets):
        select_preset(root,presets[int(choice)-1])
    elif choice.isdigit() and first_saved <= int(choice) < len(saved) + first_saved:
        target = saved[int(choice) - first_saved]
        data = json.loads((target / 'bundle.json').read_text(encoding='utf-8'))
        if data['architecture'] != architecture(root):
            raise RuntimeError('Saved bundle is for a different GPU architecture')
        (root / 'amd/pending-bundle.txt').write_text(target.name, encoding='ascii')
    else:
        raise ValueError('Invalid selection')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument('--latest', action='store_true')
    args = parser.parse_args()
    try:
        prepare(args.root, {}) if args.latest else menu(args.root)
    except (subprocess.CalledProcessError, OSError, ValueError, RuntimeError) as error:
        print('Bundle operation failed:', error, file=sys.stderr)
        sys.exit(1)
