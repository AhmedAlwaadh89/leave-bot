import base64
import json
import unittest
from datetime import date, timedelta
from unittest.mock import patch, MagicMock

from werkzeug.security import generate_password_hash

from helpers import new_session
import app as flask_app
import notifier
import portal
import leave_logic as logic
from database import Employee, LeaveRequest, PushSubscription

CSRF = 'push-token'
FCM = 'https://fcm.googleapis.com/fcm/send/abc123'
APPLE = 'https://web.push.apple.com/QWERTY'


def working_day():
    d = date.today() + timedelta(days=1)
    while d.weekday() == 4:
        d += timedelta(days=1)
    return d


class PushTestCase(unittest.TestCase):
    def setUp(self):
        self.session = new_session()
        notifier._vapid_cache = None  # the key lives in the (fresh) database
        portal._failed_logins.clear()
        flask_app.app.config['TESTING'] = True
        self.client = self.new_client()

    def tearDown(self):
        self.session.remove()

    def new_client(self):
        c = flask_app.app.test_client()
        with c.session_transaction() as s:
            s['_csrf_token'] = CSRF
        return c

    def make_emp(self, name, phone, manager=False, status='approved'):
        emp = Employee(full_name=name, phone=phone, password_hash=generate_password_hash('pass1234'),
                       is_manager=manager, status=status, daily_leave_balance=2.0, hourly_leave_balance=4.0)
        self.session.add(emp)
        self.session.commit()
        return emp.id

    def login(self, client, phone):
        return client.post('/login', data={'_csrf_token': CSRF, 'phone': phone, 'password': 'pass1234'})

    def subscribe(self, client, endpoint=FCM):
        return client.post('/me/push/subscribe', json={'endpoint': endpoint, 'keys': {'p256dh': 'BPUBKEY', 'auth': 'AUTH'}},
                           headers={'X-CSRF-Token': CSRF})


class TestPushAssets(PushTestCase):
    def test_service_worker_manifest_icon_and_key(self):
        sw = self.client.get('/sw.js')
        self.assertEqual(sw.status_code, 200)
        self.assertIn('javascript', sw.content_type)
        self.assertIn(b"addEventListener('push'", sw.data)

        manifest = self.client.get('/manifest.webmanifest').get_json(force=True)
        self.assertEqual(manifest['display'], 'standalone')
        self.assertEqual(manifest['start_url'], '/me')

        icon = self.client.get('/icon-192.png')
        self.assertEqual(icon.status_code, 200)
        self.assertTrue(icon.data.startswith(b'\x89PNG\r\n\x1a\n'))
        self.assertEqual(self.client.get('/icon-7.png').status_code, 404)

        key = self.client.get('/push/key').get_data(as_text=True)
        raw = base64.urlsafe_b64decode(key + '=' * (-len(key) % 4))
        self.assertEqual(len(raw), 65)
        self.assertEqual(raw[0], 4)  # uncompressed P-256 point
        # Stable across calls (persisted in the database)
        notifier._vapid_cache = None
        self.assertEqual(self.client.get('/push/key').get_data(as_text=True), key)

    def test_endpoint_allowlist(self):
        self.assertTrue(notifier.is_allowed_push_endpoint(FCM))
        self.assertTrue(notifier.is_allowed_push_endpoint(APPLE))
        self.assertTrue(notifier.is_allowed_push_endpoint('https://updates.push.services.mozilla.com/wpush/v2/x'))
        self.assertFalse(notifier.is_allowed_push_endpoint('https://evil.example.com/fcm.googleapis.com'))
        self.assertFalse(notifier.is_allowed_push_endpoint('http://fcm.googleapis.com/x'))
        self.assertFalse(notifier.is_allowed_push_endpoint('https://fcm.googleapis.com.evil.com/x'))


class TestSubscriptions(PushTestCase):
    def test_subscribe_requires_login_csrf_and_valid_endpoint(self):
        self.make_emp('A', '07700000001')
        self.assertEqual(self.subscribe(self.client).status_code, 302)  # not logged in
        self.login(self.client, '07700000001')
        r = self.client.post('/me/push/subscribe', json={'endpoint': FCM, 'keys': {'p256dh': 'x', 'auth': 'y'}})
        self.assertEqual(r.status_code, 400)  # no CSRF header
        self.assertEqual(self.subscribe(self.client, 'https://attacker.example/x').status_code, 400)
        self.assertEqual(self.subscribe(self.client).status_code, 200)
        self.assertEqual(self.session.query(PushSubscription).count(), 1)
        # Re-subscribing the same device does not duplicate it
        self.assertEqual(self.subscribe(self.client).status_code, 200)
        self.assertEqual(self.session.query(PushSubscription).count(), 1)

    def test_shared_phone_moves_to_last_user_and_logout_forgets_device(self):
        a = self.make_emp('A', '07700000001')
        b = self.make_emp('B', '07700000002')
        self.login(self.client, '07700000001')
        self.subscribe(self.client)
        self.assertEqual(self.session.query(PushSubscription).one().employee_id, a)
        self.client.post('/logout', data={'_csrf_token': CSRF, 'push_endpoint': FCM})
        self.assertEqual(self.session.query(PushSubscription).count(), 0)
        self.login(self.client, '07700000002')
        self.subscribe(self.client)
        self.assertEqual(self.session.query(PushSubscription).one().employee_id, b)


class TestDelivery(PushTestCase):
    def setUp(self):
        super().setUp()
        self.boss_id = self.make_emp('Boss', '07700000001', manager=True)
        self.emp_id = self.make_emp('Employee', '07700000002')
        self.boss = self.new_client()
        self.login(self.boss, '07700000001')
        self.subscribe(self.boss, APPLE)
        self.login(self.client, '07700000002')
        self.subscribe(self.client, FCM)

    def payloads(self, mock_webpush):
        return [(c.kwargs['subscription_info']['endpoint'], json.loads(c.kwargs['data'])) for c in mock_webpush.call_args_list]

    @patch('notifier.webpush')
    def test_new_request_notifies_manager_and_decision_notifies_employee(self, mock_webpush):
        d = working_day().isoformat()
        self.client.post('/me/new', data={'_csrf_token': CSRF, 'leave_type': 'يومية', 'start_date': d, 'end_date': d, 'reason': 'x'})
        sent = self.payloads(mock_webpush)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], APPLE)
        self.assertIn('طلب جديد', sent[0][1]['title'])
        self.assertEqual(sent[0][1]['url'], '/me/manage')
        call = mock_webpush.call_args_list[0].kwargs
        self.assertEqual(call['vapid_claims']['sub'][:7], 'mailto:')
        self.assertEqual(call['ttl'], 24 * 3600)

        mock_webpush.reset_mock()
        req = self.session.query(LeaveRequest).one()
        self.boss.post(f'/me/manage/request/{req.id}/approve', data={'_csrf_token': CSRF})
        sent = self.payloads(mock_webpush)
        self.assertEqual([s[0] for s in sent], [FCM])
        self.assertIn('تمت الموافقة', sent[0][1]['title'])

    @patch('notifier.webpush')
    def test_expired_subscription_is_removed(self, mock_webpush):
        gone = notifier.WebPushException('gone', response=MagicMock(status_code=410))
        mock_webpush.side_effect = gone
        sent = notifier.send_push([self.emp_id], 'hello')
        self.assertEqual(sent, 0)
        self.assertEqual(self.session.query(PushSubscription).filter_by(employee_id=self.emp_id).count(), 0)
        self.assertEqual(self.session.query(PushSubscription).filter_by(employee_id=self.boss_id).count(), 1)

    @patch('notifier.webpush')
    def test_other_errors_keep_subscription(self, mock_webpush):
        mock_webpush.side_effect = notifier.WebPushException('busy', response=MagicMock(status_code=503))
        notifier.send_push([self.emp_id], 'hello')
        self.assertEqual(self.session.query(PushSubscription).filter_by(employee_id=self.emp_id).count(), 1)

    @patch('notifier.webpush')
    def test_suspended_employee_gets_nothing_and_deleted_employee_loses_devices(self, mock_webpush):
        logic.set_employee_status(self.emp_id, logic.EMP_SUSPENDED)
        self.assertEqual(notifier.send_push([self.emp_id], 'hello'), 0)
        mock_webpush.assert_not_called()
        logic.delete_employee(self.emp_id)
        self.assertEqual(self.session.query(PushSubscription).filter_by(employee_id=self.emp_id).count(), 0)

    @patch('notifier.webpush')
    def test_test_button_and_admin_actions(self, mock_webpush):
        r = self.client.post('/me/push/test', headers={'X-CSRF-Token': CSRF})
        self.assertTrue(r.get_json()['ok'])
        self.assertEqual(self.payloads(mock_webpush)[0][1]['title'], 'إشعار تجريبي')

        # Admin dashboard approval also reaches the employee's phone
        mock_webpush.reset_mock()
        d = working_day()
        req = LeaveRequest(employee_id=self.emp_id, leave_type='يومية', start_date=d, end_date=d, reason='x',
                           status='pending', replacement_approval_status='not_required')
        self.session.add(req)
        self.session.commit()
        auth = {'Authorization': 'Basic ' + base64.b64encode(b"admin:secret").decode('ascii'), 'X-CSRF-Token': CSRF}
        self.client.post(f'/approve/{req.id}', headers=auth)
        self.assertIn(FCM, [s[0] for s in self.payloads(mock_webpush)])

    def test_home_page_has_notification_card(self):
        html = self.client.get('/me').get_data(as_text=True)
        self.assertIn('تفعيل الإشعارات', html)
        self.assertIn('manifest.webmanifest', html)


if __name__ == '__main__':
    unittest.main()
