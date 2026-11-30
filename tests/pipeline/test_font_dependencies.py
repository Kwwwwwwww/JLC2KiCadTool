from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json,os,subprocess,unittest
from jlc2kicad_tool.native.font_dependencies import snapshot,dependencies
from jlc2kicad_tool.native.evidence_cache import CacheIneligible


class FontDependenciesTest(unittest.TestCase):
    def test_content_changes_and_newly_created_font_directory_invalidate_manifest(self):
        with TemporaryDirectory() as d:
            root=Path(d);fonts=root/'fonts';fonts.mkdir();font=fonts/'local.ttf';font.write_bytes(b'font')
            config=root/'fonts.conf';config.write_text('<fontconfig/>');cache=root/'cache';cache.mkdir()
            raw=dict(version=21701,font_dirs=[str(fonts),str(root/'user-fonts')],config_dirs=[],config_files=[str(config)],cache_dirs=[str(cache)])
            initial=snapshot(raw,[(root,'<profile>')])
            font.write_bytes(b'changed');self.assertNotEqual(initial,snapshot(raw,[(root,'<profile>')]))
            font.write_bytes(b'font');self.assertEqual(initial,snapshot(raw,[(root,'<profile>')]))
            (root/'user-fonts').mkdir();self.assertNotEqual(initial,snapshot(raw,[(root,'<profile>')]))
            second=snapshot(raw,[(root,'<profile>')]);config.write_text('<fontconfig>changed</fontconfig>')
            self.assertNotEqual(second,snapshot(raw,[(root,'<profile>')]))
            second=snapshot(raw,[(root,'<profile>')]);(cache/'cache.bin').write_bytes(b'font metadata')
            self.assertNotEqual(second,snapshot(raw,[(root,'<profile>')]))

    def test_unknown_paths_and_missing_dependency_lists_are_rejected(self):
        raw=dict(version=21701,font_dirs=['relative'],config_dirs=[],config_files=[],cache_dirs=[])
        with self.assertRaises(CacheIneligible):snapshot(raw,[])
        raw['font_dirs']=[]
        with self.assertRaises(CacheIneligible):snapshot(raw,[])

    @unittest.skipUnless(os.name=='nt','Windows Fontconfig runtime')
    def test_unrecognized_diagnostics_and_external_cache_fail_closed(self):
        with TemporaryDirectory() as d:
            root=Path(d);binary=root/'bin';binary.mkdir();(binary/'python.exe').write_bytes(b'fixture')
            profile=root/'profile';profile.mkdir()
            raw=dict(version=21701,font_dirs=[str(root/'fonts')],config_dirs=[],config_files=[],cache_dirs=[str(profile/'cache')])
            def completed(stderr):return subprocess.CompletedProcess([],0,json.dumps(raw),stderr)
            with patch('jlc2kicad_tool.native.font_dependencies.subprocess.run',return_value=completed('Fontconfig error: out of memory')):
                with self.assertRaises(CacheIneligible):dependencies(binary/'kicad-cli.exe',{},profile,profile)
            for malformed in ([],{'cache_dirs':None},{'cache_dirs':['relative']}):
                result=subprocess.CompletedProcess([],0,json.dumps(malformed),'')
                with patch('jlc2kicad_tool.native.font_dependencies.subprocess.run',return_value=result):
                    with self.assertRaises(CacheIneligible):dependencies(binary/'kicad-cli.exe',{},profile,profile)
            message='Fontconfig error: "memory", line 2: SHGetFolderPathA failed'
            with patch('jlc2kicad_tool.native.font_dependencies.subprocess.run',return_value=completed(message)):
                result=dependencies(binary/'kicad-cli.exe',{},profile,profile)
                self.assertEqual(result['configuration_status'],'verified_windows_folder_fallback')
            raw['cache_dirs']=[str(root/'external')]
            with patch('jlc2kicad_tool.native.font_dependencies.subprocess.run',return_value=completed(message)):
                with self.assertRaisesRegex(CacheIneligible,'outside isolated'):dependencies(binary/'kicad-cli.exe',{},profile,profile)


if __name__=='__main__':unittest.main()
