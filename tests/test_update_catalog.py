"""Offline update discovery contracts; never launch or download a package."""
import copy
import unittest
from xcstream.update_catalog import REPOSITORY, TARGETS, Version, native_target, select_release


def release(tag='v0.9.12-beta', target='darwin-arm64'):
    name = f'XCstream-{tag[1:]}-{target}.zip'
    return dict(tag_name=tag, draft=False, prerelease=True,
                html_url=f'{REPOSITORY}/releases/tag/{tag}',
                assets=[dict(name=name, state='uploaded', size=123,
                             browser_download_url=f'{REPOSITORY}/releases/download/{tag}/{name}')])


class DiscoveryTests(unittest.TestCase):
    def test_semantic_order_including_major_minor_and_prerelease(self):
        values = ['0.9.11-beta', '0.9.11', '0.9.12-alpha', '0.9.12-beta',
                  '0.9.12-beta.2', '0.9.12-beta.10', '0.9.12-rc.1', '0.9.12',
                  '0.10.0-beta', '1.0.0-beta', '2.0.0']
        versions = [Version.parse(v) for v in values]
        self.assertEqual(sorted(reversed(versions)), versions)
        self.assertEqual(Version.parse('v1.0.0+build.1'), Version.parse('1.0.0+other'))

    def test_invalid_versions(self):
        for value in ('1.2', '01.2.3', '1.2.3-beta.01', '1.2.3\n', None, 12,
                      'v1.2.3/../../bad', '1.2.3-<html>', '1.2.3?token=x'):
            with self.subTest(value=value), self.assertRaises(ValueError): Version.parse(value)

    def test_all_native_targets_and_unsupported_platforms(self):
        for os, label in [('Darwin','darwin'), ('Windows','windows'), ('Linux','linux')]:
            for arch, mapped in [('aarch64','arm64'), ('ARM64','arm64'), ('AMD64','amd64'), ('x86_64','amd64')]:
                self.assertEqual(native_target(os,arch), f'{label}-{mapped}')
        self.assertIsNone(native_target('Linux','riscv64'))
        self.assertIsNone(native_target('FreeBSD','x86_64'))

    def test_beta_discovery_and_newest_not_api_order(self):
        result = select_release([release('v0.9.12-beta'),release('v1.0.0-beta'),release('v0.10.0-beta')],
                                '0.9.11-beta','darwin-arm64')
        self.assertEqual(result.tag, 'v1.0.0-beta')
        self.assertEqual(result.page_url, REPOSITORY+'/releases/tag/v1.0.0-beta')

    def test_current_older_missing_or_wrong_platform(self):
        for tag in ('v0.9.10-beta','v0.9.11-beta'):
            self.assertIsNone(select_release([release(tag)],'0.9.11-beta','darwin-arm64'))
        self.assertIsNone(select_release([release()],'0.9.11-beta','linux-arm64'))
        self.assertIsNone(select_release({},'0.9.11-beta','darwin-arm64'))

    def test_six_correct_package_names(self):
        for target in TARGETS:
            result = select_release([release(target=target)],'0.9.11-beta',target)
            self.assertEqual(result.target,target)
            self.assertTrue(result.package_name.endswith(target+'.zip'))

    def test_malformed_or_redirected_assets_rejected(self):
        for key, value in [('size',True),('size',0),('state','new'),
                           ('browser_download_url','https://evil.invalid/update.zip')]:
            r=release();r['assets'][0][key]=value
            self.assertIsNone(select_release([r],'0.9.11-beta','darwin-arm64'))
        for key,value in [('draft',True),('html_url','https://evil.invalid/'),('assets',{})]:
            r=release();r[key]=value
            self.assertIsNone(select_release([r],'0.9.11-beta','darwin-arm64'))

    def test_ambiguous_duplicates_fail_closed_and_input_unchanged(self):
        r=release(); before=copy.deepcopy(r)
        self.assertIsNone(select_release([r,r],'0.9.11-beta','darwin-arm64'))
        self.assertEqual(r,before)
        r['assets']*=2
        self.assertIsNone(select_release([r],'0.9.11-beta','darwin-arm64'))


if __name__ == '__main__': unittest.main()
