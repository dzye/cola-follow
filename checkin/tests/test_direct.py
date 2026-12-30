import unittest
from unittest.mock import Mock, patch
from checkin.direct import Client,Page,check
from checkin.nas import HOMES
from checkin.tests.extension_e2e import luna_picture
from checkin.tests.browser_fixture import homepage

HOME=HOMES['lunacd']
FORM="""<form action="attendance.php" method="post">Security Image:
<img src="image.php?fixture" alt="CAPTCHA">Security Code:
<input type="hidden" name="imagehash" value="fixture"><input type="text" name="imagestring">
<input type="submit" value="Check in now"></form>"""


class DirectTests(unittest.TestCase):
    def test_only_free_form(self):
        for bad in (FORM.replace('Check in now','Buy'),FORM.replace('image.php','https://other.invalid/image.php'),
                    FORM.replace('imagehash','payment'), FORM.replace('post','get'), FORM+FORM,
                    FORM.replace('Security Code:', 'Security Code: 10 credits'),FORM.replace('imagestring','login')):
            self.assertIsNone(Page(HOME,homepage('lunacd')+bad).free_form())
        self.assertIsNone(Page(HOME,homepage('lunacd',True)+FORM).free_form())

    def test_submit_once_with_fresh_receipt(self):
        nas=Mock()
        nas.may_act.return_value=True
        nas.reserve_post.return_value=True
        c=Client('lunacd',[])
        calls=[]
        def request(url,fields=None):
            calls.append((url,fields))
            if url==c.home:
                return Page(HOME,homepage('lunacd',any(v for _,v in calls)))
            if url==c.entry:
                if fields:
                    self.assertEqual(fields,dict(imagehash='fixture',imagestring='Q4T1S8'))
                    raise TimeoutError()
                return Page(HOME,homepage('lunacd')+FORM)
            return luna_picture()
        c.request=request
        with patch('checkin.direct.Client',return_value=c):
            self.assertEqual(check(nas,'lunacd','day',[],False,True),'claimed')
            self.assertEqual(check(nas,'lunacd','day',[],False,True),'claimed')
        self.assertEqual(sum(bool(data) for _,data in calls),1)
        self.assertEqual(sum(url==c.entry for url,_ in calls),2)
        nas.reserve_post.assert_called_once()

    def test_audit_never_opens_form(self):
        c=Client('lunacd',[])
        c.request=Mock(return_value=Page(HOME,homepage('lunacd')))
        with patch('checkin.direct.Client',return_value=c):
            self.assertEqual(check(Mock(),'lunacd','day',[],True,False),'available')
        c.request.assert_called_once_with(HOME)
