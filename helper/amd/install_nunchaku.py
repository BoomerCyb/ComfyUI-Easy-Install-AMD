"""Install the current public Nunchaku-AMD fork, preserving the previous copy."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

REPOSITORY = 'https://github.com/BoomerCyb/Nunchaku-AMD.git'


def install(root):
    root = Path(root).resolve()
    git_env = os.environ.copy()
    git_env.setdefault('GIT_TERMINAL_PROMPT', '0')
    git_env.setdefault('GCM_INTERACTIVE', 'never')
    target = root / 'ComfyUI/custom_nodes/ComfyUI-Nunchaku-AMD'
    workflows = root / 'ComfyUI/user/default/workflows'
    for path in (target, workflows):
        if not path.resolve().is_relative_to(root):
            raise RuntimeError('Add-on installation path is outside the installation root')
    if not (root / 'ComfyUI/main.py').is_file():
        raise RuntimeError('ComfyUI installation not found')
    staging = root / 'amd'
    if not staging.resolve().is_relative_to(root):
        raise RuntimeError('Download staging path is outside the installation root')
    staging.mkdir(parents=True, exist_ok=True)
    backup = None
    with tempfile.TemporaryDirectory(prefix='nunchaku-download-', dir=staging) as directory:
        source = Path(directory) / 'source'
        print('Downloading Nunchaku-AMD from:', REPOSITORY, flush=True)
        subprocess.run(['git', 'clone', '--depth', '1', REPOSITORY, str(source)], env=git_env, check=True)
        revision = subprocess.check_output(['git', '-C', str(source), 'rev-parse', 'HEAD'],
                                           env=git_env, text=True).strip()
        for required in ('__init__.py', 'nunchaku_amd.py', 'packed_kernel.py', 'NOTICE.txt', 'LICENSE', 'Nunchaku-AMD-Qwen-Image-2.1-Viggle-Turbo.json'):
            if not (source / required).is_file():
                raise RuntimeError('Incomplete Nunchaku repository: ' + required)
        if target.exists():
            backup = staging / 'nunchaku-backups' / datetime.now().strftime('%Y%m%d-%H%M%S-%f')
            if not backup.resolve().is_relative_to(root):
                raise RuntimeError('Backup path is outside the installation root')
            backup.parent.mkdir(parents=True, exist_ok=True)
            target.rename(backup)
            print('Previous AMD add-on saved at:', backup)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            source.rename(target)
        except OSError:
            if backup is not None:
                backup.rename(target)
            raise
        (staging / 'nunchaku-install.json').write_text(json.dumps({'repository': REPOSITORY, 'revision': revision}, indent=2), encoding='utf-8')
    workflows.mkdir(parents=True, exist_ok=True)
    for workflow in target.glob('Nunchaku-AMD-*.json'):
        dst_wf = workflows / workflow.name
        if dst_wf.is_file() and backup is not None:
            prev_wf = backup / workflow.name
            if not prev_wf.is_file() or dst_wf.read_bytes() != prev_wf.read_bytes():
                saved_wf = backup / ('user-edited-' + workflow.name)
                shutil.copy2(dst_wf, saved_wf)
                print('Preserved user-edited workflow copy at:', saved_wf)
        shutil.copy2(workflow, dst_wf)
    example = target / 'examples/nunchaku-amd-reference.png'
    if example.is_file():
        destination = root / 'ComfyUI/input' / example.name
        destination.parent.mkdir(parents=True, exist_ok=True)
        if not destination.exists():
            shutil.copy2(example, destination)
    print('Nunchaku AMD nodes and Qwen, FLUX.1/2, SDXL, SANA, T5 and LTX2 workflows installed.')
    print('Restart ComfyUI, then open a Nunchaku-AMD workflow.')
    print('Qwen 2.1 Turbo uses its dedicated runtime adapter; standard LoRA merging is unsupported.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parent.parent)
    install(parser.parse_args().root)
