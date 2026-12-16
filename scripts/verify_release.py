"""核对发行文件，在隔离环境中离线验证核心包，按需安装适配器及框架依赖。"""

import argparse
import hashlib
import re
import subprocess
import sys
import tarfile
import tomllib
import venv
import zipfile
from email.parser import BytesParser
from email.policy import default
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory


def checked_source(root: Path, source: Path, prefix: str) -> dict[str, bytes]:
    """以源码 ZIP 为基线，在仓库内同时核对提交树，离线解压时只需本地文件。"""
    with zipfile.ZipFile(source) as archive:
        if archive.comment or archive.testzip():
            raise ValueError("invalid source archive")
        files: dict[str, bytes] = {}
        for entry in archive.infolist():
            if ".git" in Path(entry.filename).parts:
                raise ValueError("invalid source archive path")
            if entry.is_dir():
                continue
            path = entry.filename.removeprefix(prefix + "/")
            if (path == entry.filename or path in files or "\\" in path or ":" in path
                    or any(part in {"", ".", ".."} for part in path.split("/"))):
                raise ValueError("invalid source archive path")
            files[path] = archive.read(entry)
    if (root / ".git").exists():
        tree = subprocess.check_output(
            ["git", "-c", "core.fsmonitor=false", "-c", "core.autocrlf=false",
             "archive", "--format=zip", "HEAD^{tree}"], cwd=root)
        with zipfile.ZipFile(BytesIO(tree)) as head:
            if files != {p: head.read(p) for p in head.namelist() if not p.endswith("/")}:
                raise ValueError("source mismatch with HEAD")
    # 仓库可能启用了 Windows 自动换行。仅在比对工作副本时接受 CRLF。
    for path, data in files.items():
        target = root / path
        if not target.is_file() or target.read_bytes().replace(b"\r\n", b"\n") != data.replace(b"\r\n", b"\n"):
            raise ValueError(f"source mismatch: {path}")
    # 从归档里的 Python 文件和最近的项目根推导源码目录，覆盖适配包及其测试，避开本地虚拟环境。
    suffixes = {".py", ".pyi", ".typed"}
    folders = set()
    for member in map(Path, files):
        if member.suffix not in suffixes:
            continue
        project = next((p for p in member.parents if (p / "pyproject.toml").as_posix() in files), Path())
        relative = member.relative_to(project)
        if len(relative.parts) > 1:
            folders.add(project / relative.parts[0])
    for folder in folders:
        for extra in (root / folder).rglob("*"):
            if extra.is_file() and extra.suffix in suffixes and extra.relative_to(root).as_posix() not in files:
                raise ValueError(f"source mismatch: {extra.name}")
    return files


def check_metadata(raw: bytes, files: dict[str, bytes], kind: str, *,
                   adapter_version: str | None = None) -> dict[str, str]:
    """按已核对的源码校验发行元数据，返回供两种发行包交叉检查的项目链接。"""
    project = tomllib.loads(files["pyproject.toml"].decode("utf-8"))["project"]
    metadata = BytesParser(policy=default).parsebytes(raw)
    fields = {
        "Name": project["name"],
        "Version": project["version"],
        "Summary": project["description"],
        "Requires-Python": project["requires-python"],
        "License-Expression": project["license"],
        "Description-Content-Type": "text/markdown",
    }
    dependencies = project.get("dependencies", [])
    if adapter_version is not None:
        pins = [d for d in dependencies if re.match(r"(?i)^dawnray[-_.]+runtime(?![\w.-])", d.strip())]
        if (project["name"] != "langchain-dawnray" or project["version"] != adapter_version
                or pins != [f"dawnray-runtime=={adapter_version}"]):
            raise ValueError("adapter version mismatch")
    elif dependencies:
        raise ValueError(f"unexpected {kind} metadata")
    if (metadata.defects or sorted(metadata.get_all("Requires-Dist", [])) != sorted(dependencies)
            or project["license"] != "MIT"):
        raise ValueError(f"unexpected {kind} metadata")
    for name, expected in fields.items():
        if metadata.get_all(name) != [expected]:
            raise ValueError(f"{kind} metadata mismatch: {name}")
    if sorted(metadata.get_all("Classifier", [])) != sorted(project.get("classifiers", [])):
        raise ValueError(f"{kind} metadata mismatch: Classifier")

    # 构建后端把 readme 写在元数据正文中。保留段落和行尾空格，只统一换行及末尾空行。
    readme = project["readme"]
    expected_body = files[readme].replace(b"\r\n", b"\n").rstrip(b"\n")
    body = metadata.get_payload(decode=True)
    if (metadata.get_all("Description") or not isinstance(body, bytes) or not expected_body
            or body.replace(b"\r\n", b"\n").rstrip(b"\n") != expected_body):
        raise ValueError(f"{kind} description mismatch: {readme}")

    links: dict[str, str] = {}
    for field in metadata.get_all("Project-URL", []):
        label, _, address = str(field).partition(", ")
        if not label or not address or label in links:
            raise ValueError(f"{kind} metadata mismatch: Project-URL")
        links[label] = address
    return links


def check_sdist(source: Path, files: dict[str, bytes], links: dict[str, str], *,
                adapter_version: str | None = None) -> None:
    """核对发行源码全量内容，仅豁免构建工具生成的文件及公开构建追加的链接。"""
    expected = {name: data for name, data in files.items() if not name.startswith(".")}
    paths = {p.relative_to(source).as_posix() for p in source.rglob("*") if p.is_file()}
    paths -= {"PKG-INFO", "setup.cfg"}
    paths = {p for p in paths if not re.fullmatch(r"src/[^/]+\.egg-info/[^/]+", p)}
    if paths != expected.keys():
        raise ValueError(f"sdist mismatch: {sorted(paths ^ expected.keys())}")
    for path, data in expected.items():
        actual = (source / path).read_bytes()
        if path == "pyproject.toml" and links and actual.startswith(data):
            suffix = actual[len(data):].decode("utf-8")
            if tomllib.loads(suffix) == {"project": {"urls": links}}:
                continue
        elif actual == data:
            continue
        raise ValueError(f"sdist mismatch: {path}")
    info = source / "PKG-INFO"
    if not info.is_file() or check_metadata(info.read_bytes(), files, "sdist", adapter_version=adapter_version) != links:
        raise ValueError("sdist mismatch: PKG-INFO or project links")


def check_wheel_source(archive: zipfile.ZipFile, package: str, files: dict[str, bytes]) -> None:
    """逐字节核对所有安装文件，包括类型标记，拒绝重复路径。"""
    expected = {p.removeprefix("src/"): b for p, b in files.items() if p.startswith(f"src/{package}/")}
    names = [p for p in archive.namelist() if p.startswith(package + "/") and not p.endswith("/")]
    if len(names) != len(expected) or {p: archive.read(p) for p in names} != expected:
        raise ValueError("wheel mismatch with source")


def check_files(dist: Path, name: str, version: str) -> tuple[Path, Path, dict[str, bytes], dict[str, str]]:
    """校验清单、独立导入路径、版本、许可、类型标记与运行依赖。"""
    package = name.replace("-", "_")
    wheel = dist / f"{package}-{version}-py3-none-any.whl"
    sdist = dist / f"{package}-{version}.tar.gz"
    source = dist / f"{name}-{version}-source.zip"
    expected = (dist / "SHA256SUMS.txt").read_text(encoding="ascii").splitlines()
    actual = []
    for path in (source, sdist, wheel):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        actual.append(f"{digest}  {path.name}")
    if actual != expected:
        raise ValueError("release checksum mismatch")
    files = checked_source(dist.parent, source, f"{name}-{version}")
    with zipfile.ZipFile(wheel) as archive:
        info = f"{package}-{version}.dist-info"
        if {p.split("/")[0] for p in archive.namelist()} != {package, info}:
            raise ValueError("unexpected top-level imports")
        archive.getinfo(f"{package}/__init__.py")
        archive.getinfo(f"{package}/py.typed")
        check_wheel_source(archive, package, files)
        if archive.read(f"{info}/licenses/LICENSE") != files["LICENSE"]:
            raise ValueError("wheel mismatch: LICENSE")
        if archive.namelist().count(f"{info}/METADATA") != 1:
            raise ValueError("wheel metadata missing or duplicated")
        links = check_metadata(archive.read(f"{info}/METADATA"), files, "wheel")
    print(actual[-1], flush=True)
    return wheel, sdist, files, links


def extract_sdist(sdist: Path, temp: Path, prefix: str) -> Path:
    """只解包当前发行版本下的普通文件和目录。"""
    with tarfile.open(sdist) as archive:
        members = archive.getmembers()
        if len({item.name for item in members}) != len(members) or any(
            not (item.isfile() or item.isdir()) or item.name.split("/")[0] != prefix
            or ".." in item.name.split("/") or "\\" in item.name for item in members
        ):
            raise ValueError("invalid sdist archive")
        archive.extractall(temp, filter="data")
    return temp / prefix


def check_adapter(dist: Path, version: str, files: dict[str, bytes], temp: Path) -> tuple[Path, Path]:
    """安装前交叉核对适配产物、核心版本和同一源码归档中的适配代码。"""
    prefix = f"langchain_dawnray-{version}"
    sdist = dist / f"{prefix}.tar.gz"
    wheel = dist / f"{prefix}-py3-none-any.whl"
    manifest = dist / "LANGCHAIN-SHA256SUMS.txt"
    if set(dist.iterdir()) != {wheel, sdist, manifest}:
        raise ValueError("unexpected adapter artifacts")
    actual = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}" for p in (sdist, wheel)]
    if manifest.read_text(encoding="ascii").splitlines() != actual:
        raise ValueError("adapter checksum mismatch")
    folder = "integrations/langchain/"
    sources = {name.removeprefix(folder): data for name, data in files.items() if name.startswith(folder)}
    with zipfile.ZipFile(wheel) as archive:
        info = f"{prefix}.dist-info"
        if ({p.split("/")[0] for p in archive.namelist()} != {"langchain_dawnray", info}
                or archive.namelist().count(f"{info}/METADATA") != 1
                or archive.read(f"{info}/licenses/LICENSE") != sources["LICENSE"]):
            raise ValueError("unexpected adapter wheel contents")
        check_wheel_source(archive, "langchain_dawnray", sources)
        links = check_metadata(archive.read(f"{info}/METADATA"), sources, "wheel", adapter_version=version)
    source = extract_sdist(sdist, temp, prefix)
    check_sdist(source, sources, links, adapter_version=version)
    return wheel, source


def guide(path: Path) -> str:
    """按行提取同一文档的 Python 示例。纯说明返回空串，未闭合的代码块须明确报错。"""
    lines = iter(path.read_text(encoding="utf-8").splitlines())
    snippets = []
    for line in lines:
        if not re.fullmatch(r"```\s*python\s*", line):
            continue
        for source in lines:
            if source.rstrip() == "```":
                break
            snippets.append(source)
        else:
            raise ValueError(f"unclosed Python example in {path.name}")
    return "\n".join(snippets)


def main() -> None:
    """从源码发行包运行测试、脚本和文档示例，导入临时环境中已安装的包。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adapter-dir", type=Path, help="Also check the adapter and install framework dependencies")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    name, version = project["name"], project["version"]
    wheel, sdist, files, links = check_files(root / "dist", name, version)
    with TemporaryDirectory() as directory:
        temp = Path(directory)
        source = extract_sdist(sdist, temp, f"{name.replace('-', '_')}-{version}")
        check_sdist(source, files, links)
        tests = source / "tests"
        examples = sorted((source / "examples").glob("[0-9]*.py"))
        if not any(tests.glob("test_*.py")) or not examples:
            raise ValueError("missing tests or examples")
        venv.create(temp / "env", with_pip=True)
        python = temp / "env" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")

        def run(*args: str, isolated: bool = True) -> None:
            """示例依赖同目录的辅助模块，允许其读取脚本目录。"""
            mode = "-I" if isolated else "-E"
            subprocess.run([python, mode, "-B", "-X", "utf8", *args], cwd=temp, check=True, timeout=120)

        run("-m", "pip", "install", "--no-index", "--no-deps", str(wheel))
        run("-m", "pip", "check")
        run("-m", "unittest", "discover", "-s", str(tests))
        for example in examples:
            print(example.name, flush=True)
            run(str(example), isolated=False)
        # 每份含示例的指南独立运行，避免其他文档的导入或变量掩盖缺失步骤。
        guides = {source / project["readme"], *source.glob("README*.md"), *(source / "docs").rglob("*.md")}
        for doc in sorted(guides):
            if code := guide(doc):
                print(f"{doc.parent.name}/{doc.name}", flush=True)
                run("-c", code)

        if args.adapter_dir:
            adapter, checkout = check_adapter(args.adapter_dir.resolve(), version, files, temp)
            print("Installing the verified adapter and testing graph recovery", flush=True)
            run("-m", "pip", "install", str(wheel), str(adapter), "langgraph-checkpoint-sqlite>=3.2,<4")
            run("-m", "pip", "check")
            run("-m", "unittest", "discover", "-s", str(checkout / "tests"))
            run(str(checkout / "examples/disk_recovery.py"))


if __name__ == "__main__":
    main()
