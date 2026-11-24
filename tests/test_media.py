"""Media download (authenticated, size caps, safe unique names) and upload (send_file)."""
import os
import re
import struct
import tempfile
import unittest

from helpers import GENERAL, AGENT_B, ME, OWNER, Env, messages
from mcc import media
from mcc.bridge import ToolError

PNG = (b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR' + struct.pack('>II', 3, 2) + b'\x08\x02\x00\x00\x00'
       + b'\x00' * 200)


def image(mxc, filename, size=None, caption=None, mime='image/png', msgtype='m.image'):
    c = {'msgtype': msgtype, 'body': caption or filename, 'filename': filename, 'url': mxc,
         'info': {'mimetype': mime}, 'm.mentions': {'user_ids': [ME]}}
    if size is not None:
        c['info']['size'] = size
    return c


class Downloads(unittest.TestCase):
    def setUp(self):
        self.env = Env(max_download_bytes=1000)
        self.hs = self.env.hs
        self.media_dir = self.env.cfg_values['media_dir']
        self.b = self.env.bridge()
        self.assertTrue(self.b.step())

    def tearDown(self):
        self.env.close()

    def files(self):
        return sorted(os.listdir(self.media_dir)) if os.path.isdir(self.media_dir) else []

    def push_for(self, eid):
        found = [m for _, m in messages(self.b.pushes) if m['event_id'] == eid]
        self.assertEqual(len(found), 1)
        return found[0]

    def test_image_is_downloaded_and_described(self):
        mxc = self.hs.add_media(PNG, 'image/png', 'cat.png')
        eid = self.hs.post(GENERAL, OWNER, content=image(mxc, 'cat.png', len(PNG), caption='look at this'))
        self.assertTrue(self.b.step())
        meta = self.push_for(eid)
        path = meta['file']
        self.assertEqual(os.path.dirname(path), self.media_dir)
        self.assertRegex(os.path.basename(path), r'^\d{8}-\d{6}-[0-9a-f]{8}-cat\.png$')
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), PNG)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.media_dir).st_mode & 0o777, 0o700)
        self.assertEqual((meta['file_type'], meta['file_size'], meta['file_name']), ('image/png', str(len(PNG)), 'cat.png'))
        content = [c for c, m in messages(self.b.pushes) if m['event_id'] == eid][0]
        self.assertTrue(content.startswith('look at this\n(sent an image: cat.png; saved locally'))
        dl = self.hs.calls('/_matrix/client/v1/media/download/example.test/')
        self.assertEqual(len(dl), 1)
        self.assertTrue(dl[0]['auth'])
        self.assertEqual([f for f in self.files() if f.startswith('.')], [])

    def test_declared_size_over_the_cap_is_not_fetched(self):
        mxc = self.hs.add_media(b'x' * 5000, 'application/pdf', 'big.pdf')
        eid = self.hs.post(GENERAL, OWNER, content=image(mxc, 'big.pdf', 5000, mime='application/pdf',
                                                         msgtype='m.file'))
        self.assertTrue(self.b.step())
        meta = self.push_for(eid)
        self.assertNotIn('file', meta)
        self.assertIn('over the 1000-byte limit', meta['file_error'])
        self.assertEqual(self.hs.calls('/media/download'), [])

    def test_actual_size_over_the_cap_is_aborted(self):
        for omit in (False, True):  # with a Content-Length header, and streamed without one
            self.hs.omit_length = omit
            mxc = self.hs.add_media(b'y' * 5000, 'video/mp4', 'clip.mp4')
            eid = self.hs.post(GENERAL, OWNER, content=image(mxc, 'clip.mp4', 10, mime='video/mp4',
                                                             msgtype='m.video'))
            self.assertTrue(self.b.step())
            meta = self.push_for(eid)
            self.assertIn('larger than the 1000-byte limit', meta['file_error'])
            self.assertEqual(self.files(), [], omit)  # nothing left behind, not even a partial file

    def test_hostile_names_and_unique_names(self):
        mxc = self.hs.add_media(b'abc', 'text/plain')
        e1 = self.hs.post(GENERAL, OWNER, content=image(mxc, '../../../etc/passwd', 3, mime='text/plain',
                                                        msgtype='m.file'))
        self.assertTrue(self.b.step())
        p1 = self.push_for(e1)['file']
        self.assertEqual(os.path.dirname(p1), self.media_dir)
        self.assertTrue(p1.endswith('-passwd.txt'), p1)  # extension from the MIME type
        # link_unique never overwrites
        tmp = os.path.join(self.media_dir, '.part-test')
        with open(tmp, 'wb') as f:
            f.write(b'second')
        p2 = media.link_unique(tmp, self.media_dir, os.path.basename(p1))
        self.assertEqual(p2, p1[:-len('.txt')] + '-2.txt')
        with open(p1, 'rb') as f:
            self.assertEqual(f.read(), b'abc')

    def test_bad_mxc_and_encrypted_attachments(self):
        e1 = self.hs.post(GENERAL, OWNER, content=image('mxc://example.test/../../x', 'a.png', 3))
        c = image(None, 'b.png', 3)
        del c['url']
        c['file'] = {'url': 'mxc://example.test/enc', 'key': {}}
        e2 = self.hs.post(GENERAL, OWNER, content=c)
        self.assertTrue(self.b.step())
        self.assertIn('invalid mxc', self.push_for(e1)['file_error'])
        self.assertIn('encrypted attachment', self.push_for(e2)['file_error'])
        self.assertEqual(self.hs.calls('/media/download'), [])

    def test_redirect_is_followed_without_the_token(self):
        self.hs.redirect_media = True
        mxc = self.hs.add_media(PNG, 'image/png', 'r.png')
        eid = self.hs.post(GENERAL, OWNER, content=image(mxc, 'r.png', len(PNG)))
        self.assertTrue(self.b.step())
        with open(self.push_for(eid)['file'], 'rb') as f:
            self.assertEqual(f.read(), PNG)
        self.assertIs(self.hs.redirect_saw_auth, False)

    def test_history_fetches_an_attachment_on_demand(self):
        self.env.write_config(download_media=False)
        b = self.env.bridge()
        mxc = self.hs.add_media(PNG, 'image/png', 'later.png')
        c = image(mxc, 'later.png', len(PNG))
        c['m.mentions'] = {}  # not for us, so not pushed; with download_media off, not fetched
        eid = self.hs.post(GENERAL, AGENT_B, content=c)
        self.assertTrue(b.step())
        self.assertEqual(self.hs.calls('/media/download'), [])
        out = b.tool_history({'event_id': eid})
        path = re.search(r'file=(\S+)', out).group(1)
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), PNG)


class Uploads(unittest.TestCase):
    def setUp(self):
        self.env = Env(max_upload_bytes=1000)
        self.hs = self.env.hs
        self.b = self.env.bridge()
        self.assertTrue(self.b.step())
        self.dir = tempfile.mkdtemp(dir=self.env.tmp)

    def tearDown(self):
        self.env.close()

    def write(self, name, data):
        p = os.path.join(self.dir, name)
        with open(p, 'wb') as f:
            f.write(data)
        return p

    def test_image_upload_with_caption(self):
        p = self.write('pic.png', PNG)
        out = self.b.tool_send_file({'path': p, 'caption': 'a picture'})
        self.assertIn('m.image', out)
        c = self.hs.room_events(GENERAL)[-1]['content']
        self.assertEqual((c['msgtype'], c['body'], c['filename']), ('m.image', 'a picture', 'pic.png'))
        self.assertEqual(c['info'], {'mimetype': 'image/png', 'size': len(PNG), 'w': 3, 'h': 2})
        server, mid = media.parse_mxc(c['url'])
        self.assertEqual(self.hs.media[mid], ('image/png', PNG, 'pic.png'))
        up = self.hs.calls('/_matrix/media/v3/upload')[0]
        self.assertEqual((up['query']['filename'], up['headers']['Content-Length']), ('pic.png', str(len(PNG))))
        self.assertIn('pic.png', self.b.tool_history({}))

    def test_other_files_and_no_caption(self):
        p = self.write('notes.txt', b'hello')
        self.b.tool_send_file({'path': p})
        c = self.hs.room_events(GENERAL)[-1]['content']
        self.assertEqual((c['msgtype'], c['body'], c['filename'], c['info']),
                         ('m.file', 'notes.txt', 'notes.txt', {'mimetype': 'text/plain', 'size': 5}))

    def test_caps_and_bad_paths(self):
        big = self.write('big.bin', b'z' * 1001)
        with self.assertRaisesRegex(ToolError, 'over the upload limit of 1000'):
            self.b.tool_send_file({'path': big})
        self.hs.upload_limit = 10
        small = self.write('s.bin', b'z' * 50)
        self.b.upload_limit = None
        with self.assertRaisesRegex(ToolError, 'over the upload limit of 10 '):
            self.b.tool_send_file({'path': small})
        self.assertEqual(self.hs.calls('/_matrix/media/v3/upload'), [])
        with self.assertRaises(ToolError):
            self.b.tool_send_file({'path': os.path.join(self.dir, 'missing.png')})
        with self.assertRaises(ToolError):
            self.b.tool_send_file({'path': self.dir})


if __name__ == '__main__':
    unittest.main()
