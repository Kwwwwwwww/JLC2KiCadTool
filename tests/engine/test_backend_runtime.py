from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch, sentinel

from jlc2kicad_tool.native import backend


class BackendRuntimeTests(TestCase):
    def test_selected_cli_is_used_for_import_and_erc(self):
        with TemporaryDirectory() as tmp:
            selected = Path(tmp) / "selected" / "kicad-cli.exe"
            selected.parent.mkdir()
            selected.touch()
            other = Path(tmp) / "other" / "kicad-cli.exe"
            other.parent.mkdir()
            other.touch()
            with patch.dict("os.environ", {"KICAD_CLI": str(other), "KICAD_ERC_CLI": str(other)}):
                self.assertEqual(backend.resolve_kicad_cli(str(selected)), selected.resolve())
                self.assertEqual(backend.resolve_erc_cli(selected), selected.resolve())

    def test_missing_explicit_cli_does_not_fall_back(self):
        with TemporaryDirectory() as tmp:
            available = Path(tmp) / "available.exe"
            available.touch()
            missing = Path(tmp) / "missing.exe"
            with patch.object(backend, "PORTABLE_RUNTIME_CLI", available), patch.dict(
                "os.environ", {"KICAD_CLI": str(available), "KICAD_ERC_CLI": str(available)}
            ):
                with self.assertRaises(backend.BackendError):
                    backend.resolve_kicad_cli(str(missing))
                with self.assertRaises(backend.BackendError):
                    backend.resolve_erc_cli(missing)

    def test_default_does_not_follow_environment_to_another_kicad(self):
        with TemporaryDirectory() as tmp:
            default = Path(tmp) / "default.exe"
            other = Path(tmp) / "other.exe"
            default.touch()
            other.touch()
            with patch.object(backend, "PORTABLE_RUNTIME_CLI", default), patch.dict(
                "os.environ", {"KICAD_CLI": str(other)}
            ):
                self.assertEqual(backend.resolve_kicad_cli(), default.resolve())

    def test_installed_environment_excludes_build_and_other_runtime(self):
        with TemporaryDirectory() as tmp:
            executable = Path(tmp) / "runtime" / "bin" / "kicad-cli.exe"
            executable.parent.mkdir(parents=True)
            font_config = executable.parent.parent / "etc" / "fonts" / "fonts.conf"
            font_config.parent.mkdir(parents=True)
            font_config.touch()
            with patch.dict("os.environ", {"KICAD_RUN_FROM_BUILD_DIR": "1", "PATH": "other-kicad-bin",
                                          "KICAD_ERC_CLI": "other-cli", "FONTCONFIG_FILE": "other-fonts"}):
                environment = backend._local_environment(Path(tmp) / "state", executable)
            self.assertNotIn("KICAD_RUN_FROM_BUILD_DIR", environment)
            self.assertNotIn("KICAD_ERC_CLI", environment)
            self.assertNotIn("other-kicad-bin", environment["PATH"])
            self.assertEqual(environment["PATH"].split(backend.os.pathsep)[0], str(executable.parent))
            self.assertEqual(environment["FONTCONFIG_FILE"], str(font_config))

    def test_analysis_uses_the_same_runner(self):
        with patch.object(backend, "run_kicad", return_value=sentinel.result) as runner:
            result = backend.run_analysis_kicad(Path("cli"), ["pcb", "drc"], Path("cwd"), Path("state"), 12)
        self.assertIs(result, sentinel.result)
        runner.assert_called_once_with(Path("cli"), ["pcb", "drc", "--all-track-errors"], Path("cwd"), Path("state"), 12)
