"""Scan workflows/Pixaroma and install or update all required custom nodes safely on AMD ROCm."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bundles import constraints, pip
import download_pixaroma
from install_lock import connect_history
import install_nunchaku
from install_wtivo_group import local_changes
import maintenance
from node_requirements import VISION_REQUIREMENTS
from offline_preview import install as install_offline_preview
from runtime import rocm_env
from self_update import sync_bundled_extensions

MANAGER_MAP_URL = 'https://raw.githubusercontent.com/Comfy-Org/ComfyUI-Manager/main/extension-node-map.json'
MANAGER_LIST_URL = 'https://raw.githubusercontent.com/Comfy-Org/ComfyUI-Manager/main/custom-node-list.json'
REGISTRY_NODE_URL = 'https://api.comfy.org/nodes/'
USER_AGENT = 'ComfyUI-Easy-Install-AMD'

UUID_RE = re.compile(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')

FRONTEND_VIRTUAL_NODES = {
    'Note', 'MarkdownNote', 'Reroute', 'PrimitiveNode',
    'Fast Groups Muter (rgthree)', 'Fast Groups Bypasser (rgthree)',
    'Fast Muter (rgthree)', 'Fast Bypasser (rgthree)',
    'Mute / Bypass Repeater (rgthree)', 'Node Collector (rgthree)',
    'Bookmark (rgthree)', 'Label (rgthree)', 'Image Comparer (rgthree)',
    'Any Switch (rgthree)', 'Context (rgthree)', 'Context Big (rgthree)',
    'Display Any (rgthree)', 'Reroute (rgthree)', 'Power Puter (rgthree)',
    'SetNode', 'GetNode', 'PixaromaSetNode', 'PixaromaGetNode',
    'easy setNode', 'easy getNode', 'easy bookmark',
}

# Packages that must never be pulled from upstream node requirements on ROCm Windows.
BLOCKED_REQ_NAMES = {
    'torch', 'torchvision', 'torchaudio', 'xformers',
    'nvidia-cublas-cu12', 'nvidia-cuda-runtime-cu12', 'nvidia-cudnn-cu12',
    'tensorrt', 'nunchaku',
}

CUDA_NUNCHAKU_URLS = {
    'https://github.com/nunchaku-ai/comfyui-nunchaku',
    'https://github.com/nunchaku-tech/comfyui-nunchaku',
}

PROBE_SCRIPT = r"""
import asyncio, json, os, re, sys
from pathlib import Path
from unittest.mock import MagicMock
from aiohttp import web

root = Path(sys.argv[1]).resolve()
comfy = root / 'ComfyUI'
sys.path.insert(0, str(comfy))
os.chdir(comfy)

loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)
import server
server.PromptServer.instance = MagicMock(routes=web.RouteTableDef(), loop=loop, app=web.Application())

import nodes
res = nodes.init_extra_nodes(init_custom_nodes=True, init_api_nodes=True)
if asyncio.iscoroutine(res):
    loop.run_until_complete(res)

loaded = set(nodes.NODE_CLASS_MAPPINGS.keys())
virtual = set(json.loads(sys.argv[2]))
for js in (comfy / 'custom_nodes').rglob('*.js'):
    txt = js.read_text(encoding='utf-8', errors='ignore')
    for m in re.finditer(r'registerNodeType\(\s*["\']([^"\']+)["\']', txt):
        virtual.add(m.group(1))

pix_dir = comfy / 'user/default/workflows/Pixaroma'
uuid_re = re.compile(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')
missing = {}

def rec(ntype, props):
    if not ntype or uuid_re.match(str(ntype)) or ntype in loaded or ntype in virtual:
        return
    d = missing.setdefault(ntype, {'count': 0, 'cnr': set(), 'aux': set()})
    d['count'] += 1
    if isinstance(props, dict):
        if props.get('cnr_id'):
            d['cnr'].add(str(props['cnr_id']))
        if props.get('aux_id'):
            d['aux'].add(str(props['aux_id']))

for wf in sorted(pix_dir.rglob('*.json')):
    try:
        data = json.loads(wf.read_text(encoding='utf-8-sig', errors='replace'))
    except Exception:
        continue
    if not isinstance(data, dict):
        continue
    sg_ids = set()
    defs = data.get('definitions')
    if isinstance(defs, dict):
        for sg in defs.get('subgraphs') or []:
            if isinstance(sg, dict):
                if sg.get('id'):
                    sg_ids.add(sg['id'])
                for n in sg.get('nodes') or []:
                    if isinstance(n, dict) and n.get('type') not in sg_ids:
                        rec(n.get('type'), n.get('properties'))
    if isinstance(data.get('nodes'), list):
        for n in data['nodes']:
            if isinstance(n, dict) and n.get('type') not in sg_ids:
                rec(n.get('type'), n.get('properties'))
    elif data and all(isinstance(v, dict) and 'class_type' in v for v in data.values()):
        for v in data.values():
            rec(v.get('class_type'), {})

out = {
    'loaded_count': len(loaded),
    'missing': {k: {'count': v['count'], 'cnr': sorted(v['cnr']), 'aux': sorted(v['aux'])}
                for k, v in sorted(missing.items())},
}
print('EZI_PIXAROMA_PROBE:' + json.dumps(out), flush=True)
"""


def _fetch_json(url: str, timeout: int = 25):
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def _clean_repo_url(url: str) -> str:
    u = url.strip().rstrip('/')
    if u.endswith('.git'):
        u = u[:-4]
    return u


def _scan_missing_nodes(py: Path, root: Path, env: dict) -> dict:
    proc = subprocess.run(
        [str(py), '-c', PROBE_SCRIPT, str(root), json.dumps(sorted(FRONTEND_VIRTUAL_NODES))],
        cwd=root, env=env, capture_output=True, text=True, errors='replace',
    )
    for line in (proc.stdout + '\n' + proc.stderr).splitlines():
        if line.startswith('EZI_PIXAROMA_PROBE:'):
            return json.loads(line[len('EZI_PIXAROMA_PROBE:'):])
    raise RuntimeError('Could not inspect ComfyUI node mappings:\n' + (proc.stderr[-1500:] or proc.stdout[-1500:]))


def _install_safe_requirements(py: Path, req_path: Path) -> None:
    raw = req_path.read_text(encoding='utf-8-sig', errors='replace')
    cleaned_lines = []
    used_vision = False
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        if re.match(r'(?i)^albumentationsx(?:\[[^\]]*\])?', stripped):
            cleaned_lines.append(VISION_REQUIREMENTS[0])
            used_vision = True
            continue
        pkg_match = re.match(r'^([A-Za-z0-9_.\-]+)', stripped)
        if pkg_match:
            pkg = re.sub(r'[-_.]+', '-', pkg_match.group(1)).lower()
            if pkg in BLOCKED_REQ_NAMES:
                print(f'  Skipping GPU-conflicting requirement {stripped!r} in {req_path.parent.name}', flush=True)
                continue
            if pkg == 'onnxruntime-gpu':
                cleaned_lines.append('onnxruntime')
                continue
        cleaned_lines.append(stripped)
    if used_vision:
        cleaned_lines.append(VISION_REQUIREMENTS[1])
    if not cleaned_lines:
        return
    with tempfile.NamedTemporaryFile(
        mode='w', encoding='utf-8', suffix='.txt', prefix='.amd-pix-req-',
        dir=req_path.parent, delete=False,
    ) as tmp:
        tmp.write('\n'.join(cleaned_lines) + '\n')
        tmp_path = Path(tmp.name)
    try:
        pip(py, 'install', '-r', str(tmp_path))
    finally:
        tmp_path.unlink(missing_ok=True)


def _install_fish_audio_deps(py: Path) -> None:
    """Pre-install FishAudioS2 runtime packages under ROCm constraints so its CUDA _restore_torch never triggers."""
    print('Installing FishAudioS2 runtime packages under AMD ROCm constraints...', flush=True)
    pip(
        py, 'install',
        'numpy', 'tqdm', 'soundfile', 'loguru', 'transformers>=4.45.2', 'einops>=0.7.0',
        'librosa>=0.10.1', 'rich>=13.5.3', 'ormsgpack', 'pydantic>=2.9.2', 'tiktoken>=0.8.0',
        'cachetools', 'zstandard>=0.22.0', 'resampy>=0.4.3', 'safetensors>=0.4.0',
        'pyrootutils>=1.0.4', 'natsort>=8.4.0', 'loralib>=0.1.2', 'hydra-core>=1.3.2',
        'flatten-dict', 'importlib-resources', 'julius', 'randomname', 'ffmpy', 'argbind', 'tensorboard',
    )
    pip(py, 'install', '--no-deps', 'descript-audiotools>=0.7.2', 'descript-audio-codec')


def _fast_forward_repo(repo_dir: Path, env: dict) -> None:
    if local_changes(repo_dir):
        print(f'Preserving local changes in {repo_dir.name}; skipping git pull.', flush=True)
        return
    if connect_history(repo_dir):
        subprocess.run(['git', 'merge', '--ff-only', 'FETCH_HEAD'], cwd=repo_dir, env=env, check=True)
    else:
        subprocess.run(['git', 'pull', '--ff-only'], cwd=repo_dir, env=env, check=True)


def _installed_repos(cn_dir: Path) -> tuple[dict[str, Path], dict[str, Path]]:
    by_name: dict[str, Path] = {}
    by_url: dict[str, Path] = {}
    for p in sorted(cn_dir.iterdir()):
        if not p.is_dir() or p.name.startswith('.'):
            continue
        by_name[p.name.lower()] = p
        git_cfg = p / '.git/config'
        if git_cfg.is_file():
            m = re.search(r'url\s*=\s*(\S+)', git_cfg.read_text(encoding='utf-8', errors='ignore'))
            if m:
                by_url[_clean_repo_url(m.group(1)).lower()] = p
    return by_name, by_url


def _resolve_repos_for_missing(missing: dict[str, dict]) -> tuple[bool, set[str], bool]:
    """Return (needs_comfy_core_update, repo_urls_to_install_or_update, needs_nunchaku_amd)."""
    needs_core = False
    needs_nunchaku = False
    repo_urls: set[str] = set()
    unresolved: dict[str, dict] = {}

    cnr_cache: dict[str, str | None] = {}
    for ntype, info in missing.items():
        cnrs = set(info.get('cnr') or [])
        auxs = set(info.get('aux') or [])
        if 'comfy-core' in cnrs:
            needs_core = True
            continue
        if ntype.startswith('Nunchaku') or any('comfyui-nunchaku' in a.lower() for a in auxs):
            needs_nunchaku = True
            continue

        resolved = None
        for cid in sorted(cnrs):
            if cid not in cnr_cache:
                try:
                    meta = _fetch_json(REGISTRY_NODE_URL + urllib.parse.quote(cid))
                    repo = meta.get('repository') or ''
                    cnr_cache[cid] = _clean_repo_url(repo) if repo.startswith('http') else None
                except Exception:
                    cnr_cache[cid] = None
            if cnr_cache[cid]:
                resolved = cnr_cache[cid]
                break

        if not resolved:
            for aid in sorted(auxs):
                if '/' in aid:
                    resolved = _clean_repo_url(f'https://github.com/{aid}')
                    break

        if resolved:
            if resolved.lower() in CUDA_NUNCHAKU_URLS:
                needs_nunchaku = True
            else:
                repo_urls.add(resolved)
        else:
            unresolved[ntype] = info

    if unresolved:
        try:
            ext_map = _fetch_json(MANAGER_MAP_URL)
            type_to_urls: dict[str, list[str]] = {}
            for url, val in ext_map.items():
                u_clean = _clean_repo_url(url)
                if 'comfyanonymous/comfyui' in u_clean.lower() or 'comfy-org/comfyui' in u_clean.lower():
                    continue
                nodes = val[0] if isinstance(val, list) and val else []
                for nt in nodes:
                    type_to_urls.setdefault(nt, []).append(u_clean)
            for ntype in list(unresolved):
                candidates = type_to_urls.get(ntype) or []
                if candidates:
                    chosen = candidates[0]
                    if chosen.lower() in CUDA_NUNCHAKU_URLS:
                        needs_nunchaku = True
                    else:
                        repo_urls.add(chosen)
                    del unresolved[ntype]
        except Exception as err:
            print(f'Warning: could not query ComfyUI-Manager catalog ({err}).', flush=True)

    if unresolved:
        print('Unmapped workflow node types (may require a newer ComfyUI or specialized node):',
              ', '.join(sorted(unresolved)), flush=True)

    return needs_core, repo_urls, needs_nunchaku


def main(root: Path) -> int:
    root = root.resolve()
    py = root / 'python_embeded/python.exe'
    if not py.is_file():
        py = Path(sys.executable)
    comfy = root / 'ComfyUI'
    cn_dir = comfy / 'custom_nodes'
    pix_dir = comfy / 'user/default/workflows/Pixaroma'
    constraint = root / 'amd/amd-constraints.txt'

    os.environ.setdefault('GIT_TERMINAL_PROMPT', '0')
    os.environ.setdefault('GCM_INTERACTIVE', 'never')
    os.environ.update(rocm_env(root, py=py))
    constraints(py, constraint)
    os.environ['PIP_CONSTRAINT'] = str(constraint)
    os.environ['UV_CONSTRAINT'] = str(constraint)
    env = os.environ.copy()

    if not pix_dir.is_dir() or not any(pix_dir.rglob('*.json')):
        print('No Pixaroma workflows found locally yet — downloading Pixaroma workflows first...', flush=True)
        download_pixaroma.main(root)

    wf_count = sum(1 for _ in pix_dir.rglob('*.json'))
    print(f'Scanning {wf_count} Pixaroma workflow(s) against installed ComfyUI nodes...', flush=True)
    scan = _scan_missing_nodes(py, root, env)
    missing = scan['missing']

    if not missing:
        print(f'All {wf_count} Pixaroma workflows are satisfied ({scan["loaded_count"]} node classes loaded).', flush=True)
        return 0

    needs_core, repo_urls, needs_nunchaku = _resolve_repos_for_missing(missing)
    by_name, by_url = _installed_repos(cn_dir)
    nunchaku_installed = (cn_dir / 'ComfyUI-Nunchaku-AMD/__init__.py').is_file()

    if not needs_core and not repo_urls and needs_nunchaku and nunchaku_installed:
        print(f'All cross-platform Pixaroma nodes are installed ({scan["loaded_count"]} node classes loaded; '
              'ComfyUI-Nunchaku-AMD is installed for Radeon INT4/FP4 workflows).', flush=True)
        return 0

    if needs_core:
        print('\n=== Updating ComfyUI core for newer Pixaroma episode nodes ===', flush=True)
        maintenance._update_comfyui_checkout(comfy, stable=False)
        install_offline_preview(comfy)
        sync_bundled_extensions(root)
        pip(py, 'install', '-r', str(comfy / 'requirements.txt'))

    for url in sorted(repo_urls):
        repo_name = url.rstrip('/').split('/')[-1]
        if repo_name in maintenance.DEAD_NODES:
            continue
        is_fish = 'fishaudios2' in repo_name.lower() or 'fish-audio-s2' in repo_name.lower()
        existing = by_url.get(url.lower()) or by_name.get(repo_name.lower())
        # GitLab mirror fallback for ComfyUI-Pixaroma
        if not existing and repo_name.lower() == 'comfyui-pixaroma':
            existing = by_name.get('comfyui-pixaroma')

        if is_fish:
            _install_fish_audio_deps(py)

        if existing:
            print(f'\n=== Updating installed custom node: {existing.name} ===', flush=True)
            _fast_forward_repo(existing, env)
            target_dir = existing
        else:
            target_dir = cn_dir / repo_name
            print(f'\n=== Cloning missing custom node: {repo_name} ({url}) ===', flush=True)
            subprocess.run(['git', 'clone', '--depth', '1', url + '.git', str(target_dir)], env=env, check=True)

        if not is_fish:
            for req_name in ('requirements-runtime.txt', 'requirements.txt'):
                req_file = target_dir / req_name
                if req_file.is_file():
                    _install_safe_requirements(py, req_file)

    if needs_nunchaku and not nunchaku_installed:
        import torch
        gpu_name = torch.cuda.get_device_name(0) if torch.cuda.is_available() else ''
        arch = getattr(torch.cuda.get_device_properties(0), 'gcnArchName', '') if torch.cuda.is_available() else ''
        if arch.startswith('gfx1201') and 'RX 9070 XT' in gpu_name.upper():
            print('\n=== Installing ComfyUI-Nunchaku-AMD (AMD Radeon replacement for CUDA ComfyUI-nunchaku) ===', flush=True)
            install_nunchaku.install(root)
        else:
            print('\nSkipping upstream ComfyUI-nunchaku (NVIDIA CUDA-only; Nunchaku-AMD requires RX 9070 XT).', flush=True)

    maintenance.patch_rgthree(cn_dir)

    # Verify ROCm PyTorch remains intact and rescan workflows
    subprocess.run(
        [str(py), '-c', 'import torch; assert torch.version.hip, "ROCm PyTorch missing!"; '
                        'print("Verified ROCm PyTorch:", torch.__version__, "HIP:", torch.version.hip)'],
        cwd=root, env=env, check=True,
    )
    post = _scan_missing_nodes(py, root, env)
    rem = [k for k in post['missing'] if not k.startswith('Nunchaku')]
    print(f'\nPixaroma custom node setup complete: {post["loaded_count"]} node classes ready '
          f'({len(rem)} unresolved non-CUDA node types).', flush=True)
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parent.parent)
    raise SystemExit(main(parser.parse_args().root))
