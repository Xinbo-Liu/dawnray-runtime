"""版本号相同也要核对实际源码、测试与安装内容。"""

import hashlib
import runpy
import tomllib
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_BUILD = runpy.run_path(str(_SCRIPTS / "build_release.py"))
_VERIFY = runpy.run_path(str(_SCRIPTS / "verify_release.py"))


class ReleasePolicyTests(unittest.TestCase):
    """在临时文件中演练从内部验收到公开版本的切换。"""

    def test_adapter_must_have_the_same_version_and_exact_pin(self) -> None:
        check = _BUILD["check_adapter_version"]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / "integrations/langchain/pyproject.toml"
            manifest.parent.mkdir(parents=True)
            for version, pin in (("0.1.0b2", "==0.1.0b2"), ("0.1.0b3", "==0.1.0b2"),
                                 ("0.1.0b2", "==0.1.0b1"), ("0.1.0b2", ">=0.1.0b2")):
                manifest.write_text(f'[project]\nname = "langchain-dawnray"\nversion = "{version}"\n'
                                    f'dependencies = ["dawnray-runtime{pin}"]\n', encoding="utf-8")
                if version == "0.1.0b2" and pin == "==0.1.0b2":
                    check(root, version)
                else:
                    with self.assertRaisesRegex(ValueError, "adapter version"):
                        check(root, "0.1.0b2")

    def test_adapter_metadata_checks_built_version_and_runtime_pin(self) -> None:
        check = _VERIFY["check_metadata"]
        files = {
            "pyproject.toml": (b'[project]\nname="langchain-dawnray"\nversion="1.2.3"\n'
                               b'description="Adapter"\nrequires-python=">=3.12"\n'
                               b'license="MIT"\nreadme="README.md"\ndependencies=["dawnray-runtime==1.2.3"]'),
            "README.md": b"Guide",
        }
        raw = (b"Metadata-Version: 2.4\nName: langchain-dawnray\nVersion: 1.2.3\nSummary: Adapter\n"
               b"Requires-Python: >=3.12\nLicense-Expression: MIT\nDescription-Content-Type: text/markdown\n"
               b"Requires-Dist: dawnray-runtime==1.2.3\n\nGuide")
        for kind in ("wheel", "sdist"):
            self.assertEqual(check(raw, files, kind, adapter_version="1.2.3"), {})
            for broken in (raw.replace(b"==1.2.3", b">=1.2.3"), raw.replace(b"Version: 1.2.3", b"Version: 1.2.4")):
                with self.assertRaises(ValueError):
                    check(broken, files, kind, adapter_version="1.2.3")

    def test_release_channels_and_tags(self) -> None:
        channel = _BUILD["release_channel"]
        self.assertEqual(channel("0.1.0a6", "", public=False), "Alpha")
        for version, expected in (("0.1.0b1", "Beta"), ("1.12.3", "Stable")):
            for public in (False, True):
                self.assertEqual(channel(version, "", public=public), expected)
                self.assertEqual(channel(version, "v" + version, public=public), expected)
        for version in ("0.1.0a6", "0.1.0rc1", "0.1.0.dev1", "0.1.0+dev", "0.1.0.post1",
                        "1.0", "01.0.0", "0.1.0b", "0.1.0b01", "0.1.0b1\n"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                channel(version, "v" + version, public=True)
        for tag in ("0.1.0b1", "v0.1.0", "v0.1.0b2"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                channel("0.1.0b1", tag, public=True)

    def test_public_package_links_follow_the_release_tag(self) -> None:
        links = _BUILD["project_links"]
        name = "dawnray-runtime"
        self.assertEqual(links("", name, "v0.1.0a6"), "")
        with self.assertRaises(ValueError):
            links("example/dawnray-runtime-dev", name, "v0.1.0b1")
        for tag in ("", "v0.1.0b1", "v1.0.0"):
            urls = tomllib.loads(links("example/" + name, name, tag))["project"]["urls"]
            base = f"https://github.com/example/{name}/blob/{tag or 'main'}"
            self.assertEqual(urls["Documentation"], base + "/README.md")
            self.assertEqual(urls["Changelog"], base + "/CHANGELOG.md")

    def test_release_documents_follow_the_current_version(self) -> None:
        check = _BUILD["check_release_docs"]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            files = {
                "README.md": "Python · Beta\n",
                "README.zh-CN.md": "标准库 · Beta\n",
                "PYPI.md": "MIT · Beta\n",
                "CHANGELOG.md": "# Changelog\n\n## 0.1.0b1 · Beta\n\nNew features\n\n## 0.1.0a6 · Alpha\n",
                "pyproject.toml": ('[project]\nversion = "0.1.0b1"\nreadme = "PYPI.md"\n'
                                   'classifiers = ["Development Status :: 4 - Beta"]\n'),
            }
            for name, text in files.items():
                (root / name).write_text(text, encoding="utf-8")
            check(root, "Beta")
            for name, text in files.items():
                with self.subTest(name=name):
                    stale = text.replace("0.1.0b1", "0.1.0b2") if name == "CHANGELOG.md" else text.replace("Beta", "Alpha")
                    (root / name).write_text(stale, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, name):
                        check(root, "Beta")
                    (root / name).write_text(text, encoding="utf-8")


class ReleaseTests(unittest.TestCase):
    """用独立的小型文件树检查产物来源，不执行二次构建或网络操作。"""

    def setUp(self) -> None:
        """文件树模拟 Windows 检出，ZIP 保持原始换行。"""
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "source"
        self.files = {
            "tests/test_sample.py": b"assert True\n",
            "examples/01_sample.py": b"print(1)\n",
            "src/sample/__init__.py": b"VALUE = 1\n",
            "src/sample/py.typed": b"",
            "pyproject.toml": (b'[project]\nname = "sample"\nversion = "1"\ndescription = "Sample"\n'
                               b'readme = "ABOUT.md"\nlicense = "MIT"\nrequires-python = ">=3.12"\n'),
            "LICENSE": b"MIT\n",
            "ABOUT.md": "# 示例\n\n保留正文中的空行和换行。\n".encode(),
            "README.md": b"# Sample\n",
        }
        self.archive = Path(tmp.name) / "sample.zip"
        with ZipFile(self.archive, "w") as z:
            for name, data in self.files.items():
                z.writestr("sample-1/" + name, data)
                target = self.root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data.replace(b"\n", b"\r\n"))

    def metadata(self, headers: bytes = b"") -> bytes:
        """在同一份标准元数据中按需加入公开仓库链接。"""
        return (b"Metadata-Version: 2.4\nName: sample\nVersion: 1\nSummary: Sample\n"
                b"License-Expression: MIT\nRequires-Python: >=3.12\nDescription-Content-Type: text/markdown\n"
                + headers + b"\n" + self.files["ABOUT.md"])

    def write_candidate(self, metadata: bytes) -> Path:
        """生成与内容相符的校验清单，确保失败来自包元数据比对。"""
        dist = self.root / "dist"
        dist.mkdir(exist_ok=True)
        source = dist / "sample-1-source.zip"
        source.write_bytes(self.archive.read_bytes())
        sdist = dist / "sample-1.tar.gz"
        # check_files 在解包前只需要源码发行包的摘要，解包后的内容由 check_sdist 单独验证。
        sdist.write_bytes(b"sample")
        wheel = dist / "sample-1-py3-none-any.whl"
        with ZipFile(wheel, "w") as archive:
            for name, content in self.files.items():
                if name.startswith("src/"):
                    archive.writestr(name.removeprefix("src/"), content)
            archive.writestr("sample-1.dist-info/licenses/LICENSE", self.files["LICENSE"])
            archive.writestr("sample-1.dist-info/METADATA", metadata)
        lines = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n" for p in (source, sdist, wheel)]
        (dist / "SHA256SUMS.txt").write_text("".join(lines), encoding="ascii")
        return dist

    def test_wheel_description_matches_committed_readme(self) -> None:
        """包名、版本、代码与校验和都正确时，依然拒绝旧说明或重复的说明字段。"""
        check = _VERIFY["check_files"]
        current = self.metadata()
        with redirect_stdout(StringIO()):
            check(self.write_candidate(current.replace(b"\n", b"\r\n")), "sample", "1")
        for invalid in (
            current.replace(self.files["ABOUT.md"], b"old description\n"),
            current.replace(self.files["ABOUT.md"], b""),
            current.replace(b"text/markdown", b"text/plain"),
            current.replace(b"Summary: Sample", b"Summary: Earlier"),
            current.replace(b">=3.12", b">=3.9"),
            b"Classifier: Development Status :: 3 - Alpha\n" + current,
            b"Description: stale\n" + current,
        ):
            with self.subTest(metadata=invalid), self.assertRaisesRegex(ValueError, "wheel"):
                check(self.write_candidate(invalid), "sample", "1")

    def test_sdist_metadata_matches_source_and_wheel(self) -> None:
        """源码发行包内的生成字段也要与项目配置、包说明和已核实的链接一致。"""
        for name, data in self.files.items():
            (self.root / name).write_bytes(data)
        info = self.root / "PKG-INFO"
        info.write_bytes(self.metadata())
        check = _VERIFY["check_sdist"]
        check(self.root, self.files, {})
        for invalid in (
            self.metadata().replace(self.files["ABOUT.md"], b"stale\n"),
            self.metadata().replace(b"Version: 1\n", b"Version: 2\n"),
            self.metadata(b"Project-URL: Repository, https://example.org/other\n"),
        ):
            info.write_bytes(invalid)
            with self.subTest(metadata=invalid), self.assertRaisesRegex(ValueError, "sdist"):
                check(self.root, self.files, {})

    def test_source_rejects_stale_files_even_when_names_match(self):
        """离线解压时允许 Windows 换行，拒绝同名测试、源码、示例和文档内容漂移。"""
        check = _VERIFY["checked_source"]
        self.assertEqual(check(self.root, self.archive, "sample-1"), self.files)
        for name, data in self.files.items():
            with self.subTest(name=name):
                target = self.root / name
                target.write_bytes(data + b"# changed\n")
                with self.assertRaisesRegex(ValueError, "source mismatch"):
                    check(self.root, self.archive, "sample-1")
                target.write_bytes(data)
        (self.root / "tests/test_new.py").write_bytes(b"assert True")
        with self.assertRaisesRegex(ValueError, "source mismatch"):
            check(self.root, self.archive, "sample-1")

    def test_sdist_only_allows_the_generated_project_links(self):
        """公开构建可以附加项目链接，不能借此改变测试或项目元数据。"""
        check = _VERIFY["check_sdist"]
        links = {"Repository": "https://github.com/example/sample"}
        suffix = b'\n[project.urls]\nRepository = "https://github.com/example/sample"\n'
        for name, data in self.files.items():
            (self.root / name).write_bytes(data)
        (self.root / "PKG-INFO").write_bytes(self.metadata(b"Project-URL: Repository, https://github.com/example/sample\n"))
        config = self.root / "pyproject.toml"
        config.write_bytes(self.files["pyproject.toml"] + suffix)
        check(self.root, self.files, links)
        with self.assertRaisesRegex(ValueError, "sdist mismatch"):
            check(self.root, self.files, {})
        config.write_bytes(self.files["pyproject.toml"] + b'version = "2"\n' + suffix)
        with self.assertRaisesRegex(ValueError, "sdist mismatch"):
            check(self.root, self.files, links)
        config.write_bytes(self.files["pyproject.toml"])
        (self.root / "tests/test_sample.py").write_bytes(b"assert False\n")
        with self.assertRaisesRegex(ValueError, "sdist mismatch"):
            check(self.root, self.files, {})
        (self.root / "tests/test_sample.py").write_bytes(self.files["tests/test_sample.py"])
        (self.root / "tests/test_extra.py").write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "sdist mismatch"):
            check(self.root, self.files, {})

    def test_wheel_matches_package_payload(self):
        """相同版本的包少文件、多文件或正文变化都不能通过。"""
        check = _VERIFY["check_wheel_source"]
        package = {k.removeprefix("src/"): v for k, v in self.files.items() if k.startswith("src/")}
        for payload in (package, {"sample/__init__.py": b"VALUE = 1\n"},
                        {**package, "sample/extra.py": b""}, {**package, "sample/__init__.py": b"VALUE = 2\n"}):
            with self.subTest(files=tuple(payload)):
                path = self.root / "sample.whl"
                with ZipFile(path, "w") as z:
                    for name, data in payload.items():
                        z.writestr(name, data)
                with ZipFile(path) as z:
                    if payload == package:
                        check(z, "sample", self.files)
                    else:
                        with self.assertRaisesRegex(ValueError, "wheel mismatch"):
                            check(z, "sample", self.files)
