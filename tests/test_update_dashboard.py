"""Shared status read is nonblocking; dashboard provides a link, not controls."""
import unittest
from unittest.mock import Mock,patch
import test_acquisition_recent_events as fixture


class DashboardTests(unittest.TestCase):
    def test_notification_and_no_notification_preserve_title_and_uptime(self):
        test=fixture.AcquisitionEvents();test.setUp();self.addCleanup(test.doCleanups)
        service=Mock()
        for notice in (None,dict(version='v0.9.12-beta',url='https://github.com/Xboxilla/XCstream/releases/tag/v0.9.12-beta')):
            service.notification.return_value=notice
            with patch.dict(fixture.G,_UPDATE_SERVICE=service):
                status=fixture.M['_build_status_dict']()
                document=fixture.M['_render_web_header'](status)
            self.assertIn('id="product-title"',document)
            self.assertIn('id="header-uptime"',document)
            self.assertIn('id="update-notice"',document)
            self.assertEqual(status['update_available'],notice)
            if notice:self.assertIn('Update available: v0.9.12-beta ↗',document)
            else:self.assertIn(' hidden',document)
        self.assertEqual([c[0] for c in service.method_calls],['notification','notification'])

    def test_external_link_rejected_no_web_install_controls(self):
        test=fixture.AcquisitionEvents();test.setUp();self.addCleanup(test.doCleanups)
        status=fixture.M['_build_status_dict']()
        status['update_available']=dict(version='v0.9.12-beta',url='https://evil.invalid')
        html=fixture.M['_render_web_header'](status)
        self.assertNotIn('evil.invalid',html)
        self.assertIn(' hidden',html)
        self.assertNotIn('Update and launch',html)
        self.assertIn('notice.hidden=!valid',fixture.M['_web_status_script']())


if __name__=='__main__':unittest.main()
