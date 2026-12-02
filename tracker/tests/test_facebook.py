"""Facebook collection is read-only and partial; tests use mocked browser data."""
import json
import sqlite3
from types import SimpleNamespace

import pytest

from conftest import vn
from video_tracker import cli, config, core, db, facebook, metrics, report

GROUP = '1234'
USER = '5678'
POST = 'https://www.facebook.com/groups/1234/posts/111/'
REEL = 'https://www.facebook.com/reel/222'


def sample():
    return {'group_id': GROUP, 'items': [
        {'kind': 'post', 'author_id': USER, 'url': POST, 'date_label': 'Thứ Hai, 16 Tháng 11, 2026 lúc 09:00', 'reaction_text': '9', 'comment_text': '0'},
        {'kind': 'comment_reel', 'author_id': USER, 'url': REEL, 'date_label': 'Thứ Ba, 17 Tháng 11, 2026 lúc 09:00', 'reaction_text': '99', 'comment_text': '99'},
        {'kind': 'comment_reel', 'author_id': USER, 'url': REEL, 'date_label': 'Thứ Ba, 17 Tháng 11, 2026 lúc 09:00'},
        {'kind': 'post', 'author_id': '999', 'url': POST, 'date_label': 'Thứ Hai, 16 Tháng 11, 2026'},
    ]}


def setup(con):
    core.add_student(con, 'Lan', 1)
    facebook.configure(con, 'S01', GROUP, USER)


def test_partial_capture_counts_both_and_never_declares_missing(con, settings, freeze_time):
    freeze_time(vn(2026, 11, 18))
    setup(con)
    result = facebook.record_capture(con, 'S01', sample())
    assert result['observed'] == 2
    week = core.week_progress(con, settings=settings)['students'][0]
    assert week['count'] == 2 and week['status'] == 'insufficient_data'
    assert {v['kind'] for v in week['videos']} == {'post', 'comment_reel'}
    assert 'chưa đủ dữ liệu' in report.build_report(con, settings, 0)['text'].lower()
    rows = {row['kind']: row for row in facebook.items(con, 'S01')}
    assert (rows['post']['view_count'], rows['post']['reaction_count'], rows['post']['comment_count']) == (None, 9, 0)
    assert (rows['comment_reel']['view_count'], rows['comment_reel']['reaction_count'], rows['comment_reel']['comment_count']) == (None, None, None)
    assert core.sync_status(con)[0]['status'] == 'partial'


def test_missing_dates_unknown_numbers_and_no_carry_forward(con, freeze_time):
    freeze_time(vn(2026, 11, 18))
    setup(con)
    data = sample()
    data['items'] = [data['items'][0]]
    data['items'][0].update(date_label='13 giờ trước', reaction_text='1,2K', comment_text='hidden')
    facebook.record_capture(con, 'S01', data)
    row = facebook.items(con, 'S01')[0]
    assert row['published_date'] is None
    assert row['reaction_count'] is None and row['comment_count'] is None
    assert core.week_progress(con)['students'][0]['count'] == 0
    assert core.week_progress(con)['students'][0]['status'] == 'insufficient_data'


def test_metric_history_day_week_and_manual_provenance(con, freeze_time):
    freeze_time(vn(2026, 11, 16))
    setup(con)
    facebook.record_capture(con, 'S01', sample())
    freeze_time(vn(2026, 11, 17))
    facebook.observe(con, 'S01', REEL, {'view_count': 100, 'reaction_count': 10, 'comment_count': None})
    freeze_time(vn(2026, 11, 18))
    facebook.observe(con, 'S01', REEL, {'view_count': 120, 'reaction_count': 13, 'comment_count': 0})
    reel = next(v for v in metrics.history(con, 'S01', 'day', 1)['videos'] if v['url'] == REEL)
    period = reel['periods'][0]
    assert period['values'] == {'view_count': 120, 'reaction_count': 13, 'comment_count': 0}
    assert period['change'] == {'view_count': 20, 'reaction_count': 3, 'comment_count': None}
    assert period['source'] == 'manual'
    freeze_time(vn(2026, 11, 24))
    facebook.observe(con, 'S01', REEL, {'view_count': 150, 'reaction_count': None, 'comment_count': 2})
    reel = next(v for v in metrics.history(con, 'S01', 'week', 1)['videos'] if v['url'] == REEL)
    assert reel['periods'][0]['change'] == {'view_count': 30, 'reaction_count': None, 'comment_count': 2}


def test_identity_group_and_reassignment(con, freeze_time):
    freeze_time(vn(2026, 11, 18))
    setup(con)
    core.add_student(con, 'Mai')
    with pytest.raises(ValueError):
        facebook.configure(con, 'S02', GROUP, USER)
    with pytest.raises(ValueError):
        facebook.record_capture(con, 'S01', {'group_id': 'other', 'items': []})
    facebook.record_capture(con, 'S01', sample())
    facebook.configure(con, 'S01', GROUP, '1111')
    assert facebook.items(con, 'S01') == []
    with pytest.raises(ValueError):
        facebook.configure(con, 'S02', GROUP, USER)
    assert core.week_progress(con)['students'][0]['count'] == 0
    with pytest.raises(ValueError):
        facebook.observe(con, 'S01', POST, {'view_count': 1})


@pytest.mark.parametrize('bad', [-1, True, 1.5, 2**63])
def test_invalid_manual_metrics(con, freeze_time, bad):
    freeze_time(vn(2026, 11, 18))
    setup(con)
    facebook.record_capture(con, 'S01', sample())
    with pytest.raises(ValueError):
        facebook.observe(con, 'S01', POST, {'view_count': bad})


def test_opencli_isolation_and_failure_recorded(con, settings, monkeypatch, freeze_time):
    freeze_time(vn(2026, 11, 18))
    setup(con)
    monkeypatch.setenv('TRACKER_API_TOKEN', 'do-not-pass')
    monkeypatch.setenv('OPENAI_API_KEY', 'do-not-pass')
    monkeypatch.setattr(facebook.shutil, 'which', lambda x: '/fake/opencli')
    def run(argv, **kwargs):
        assert argv[:3] == ['opencli', 'browser', 'eval']
        assert 'TRACKER_API_TOKEN' not in kwargs['env'] and 'OPENAI_API_KEY' not in kwargs['env']
        return SimpleNamespace(returncode=0, stdout=json.dumps({'ok': True, 'data': sample()}))
    monkeypatch.setattr(facebook.subprocess, 'run', run)
    assert facebook.sync(con, 'S01', 'safe_session')['observed'] == 2
    con.close()
    monkeypatch.setattr(facebook.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=1))
    assert cli.main(['--db', str(settings.db), 'facebook-sync', 'S01', '--session', 'safe_session']) == 1
    con2 = db.connect(settings.db)
    assert core.sync_status(con2)[0]['status'] == 'failed'
    assert core.week_progress(con2)['students'][0]['status'] == 'insufficient_data'
    con2.close()


def test_v4_migration_keeps_old_data_and_fks(tmp_path):
    path = tmp_path / 'v4.sqlite3'
    con = sqlite3.connect(path)
    con.executescript(db.SQL_V1 + db.SQL_V2 + db.SQL_V3 + db.SQL_V4 + 'PRAGMA user_version=4;')
    con.execute("INSERT INTO students(code,name,weekly_goal,created_at) VALUES ('S01','Lan',3,'x')")
    con.execute("INSERT INTO videos(student_id,platform,video_key,url,published_date,source,created_at) VALUES (1,'tiktok','1','u','2026-11-10','observed','x')")
    con.commit(); con.close()
    con = db.connect(path)
    assert con.execute('PRAGMA user_version').fetchone()[0] == 5
    assert con.execute('SELECT count(*) FROM videos').fetchone()[0] == 1
    assert con.execute('PRAGMA foreign_key_check').fetchall() == []
    con.close()


def test_cli_and_mcp_history(con, settings, freeze_time, capsys):
    from video_tracker import mcp_server
    freeze_time(vn(2026, 11, 18))
    setup(con)
    facebook.record_capture(con, 'S01', sample())
    con.close()
    freeze_time(vn(2026, 11, 18, 12, 1))
    assert cli.main(['--db', str(settings.db), 'facebook-observe', 'S01', REEL,
                     '--views', '330', '--reactions', '10']) == 0
    assert cli.main(['--db', str(settings.db), 'facebook-items', 'S01']) == 0
    output = capsys.readouterr().out
    assert 'xem: 330' in output and 'cảm xúc: 10' in output and 'bình luận: thiếu dữ liệu' in output
    assert cli.main(['--db', str(settings.db), 'metrics', 'S01', '--period', 'day', '--count', '1']) == 0
    output = capsys.readouterr().out
    assert 'cảm xúc: 10' in output and 'nguồn: manual' in output
    check = db.connect(settings.db)
    data = mcp_server.mcp_student_history(check, 'S01', 1, settings, 'day', 1, 0)
    reel = next(x for x in data['video_metrics']['videos'] if x['url'] == REEL)
    assert reel['periods'][0]['values']['view_count'] == 330
    assert reel['periods'][0]['values']['comment_count'] is None
    assert data['weeks'][0]['status'] == 'insufficient_data'
    facebook.unconfigure(check, 'S01')
    assert facebook.items(check, 'S01') == []
    assert check.execute('SELECT count(*) FROM facebook_items').fetchone()[0] == 2
    facebook.configure(check, 'S01', GROUP, USER)
    assert len(facebook.items(check, 'S01')) == 2
    check.close()


def test_repeated_reel_does_not_rewrite_first_share_date(con, freeze_time):
    freeze_time(vn(2026, 11, 18))
    setup(con)
    facebook.record_capture(con, 'S01', sample())
    later = sample()
    later['items'][1]['date_label'] = 'Thứ Tư, 18 Tháng 11, 2026 lúc 09:00'
    later['items'][2]['date_label'] = 'Thứ Tư, 18 Tháng 11, 2026 lúc 09:00'
    freeze_time(vn(2026, 11, 18, 12, 1))
    facebook.record_capture(con, 'S01', later)
    reel = next(row for row in facebook.items(con, 'S01') if row['url'] == REEL)
    assert reel['published_date'] == '2026-11-17'
