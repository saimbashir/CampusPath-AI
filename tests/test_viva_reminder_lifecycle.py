"""Per-account assigned-viva reminders track submission and availability, not grades."""
from datetime import timedelta
from app.db import SessionLocal
from app.models import Course,Notification,VivaExam,OralSession,now
from tests.test_universal_viva import course_flow,create_exam,MATERIALS
from tests.test_workflows import good


def rows_for(client,eid):
    return [n for n in good(client.get('/api/notifications')) if n.get('viva_id')==eid]


def state_for(client,cid,eid):
    return next(v for v in good(client.get(f'/api/courses/{cid}/vivas')) if v['id']==eid)


def test_submission_clears_only_own_reminders_and_preserves_records(clients):
    teacher,student,cid,rid,_=course_flow(clients,*MATERIALS[2])
    peer,pu=clients('ahmed@campuspath.demo')
    with SessionLocal() as db:code=db.get(Course,cid).enrollment_code
    good(peer.post('/api/courses/join',json={'code':code}))
    ex=create_exam(teacher,cid,rid,ends=(now()+timedelta(hours=1)).isoformat());eid=ex['id']
    old=rows_for(student,eid);assert {n['title'] for n in old}=={'New assigned viva','Viva due soon'}
    good(student.post(f"/api/notifications/{old[0]['id']}/read"))
    assert len(rows_for(peer,eid))==2
    session=good(student.post(f'/api/vivas/{eid}/start'))
    assert state_for(student,cid,eid)['availability']=='IN_PROGRESS'
    assert len(rows_for(student,eid))==2
    receipt=good(student.post(f"/api/oral-sessions/{session['id']}/answer",json={'turn':0,'transcript':'Sample answer about reliable delivery.'}))
    assert receipt['complete'] and receipt['status']=='SUBMITTED'
    assert rows_for(student,eid)==[] and len(rows_for(peer,eid))==2
    own=state_for(student,cid,eid);other=state_for(peer,cid,eid)
    assert own['availability']=='SUBMITTED' and own['session_id']==session['id']
    assert other['availability']=='AVAILABLE' and other['session_id'] is None
    assert 'confirmed_marks' not in own and 'ai_proposed_marks' not in own
    assert any(n['target']=='oral-review' for n in good(teacher.get('/api/notifications')))
    with SessionLocal() as db:
        assert db.get(OralSession,session['id']) is not None
        assert all(db.get(Notification,n['id']) is not None for n in old)
        exrow=db.get(VivaExam,eid);exrow.config={**exrow.config,'ends':(now()-timedelta(seconds=1)).isoformat()};db.commit()
    assert rows_for(student,eid)==[]
    assert state_for(student,cid,eid)['availability']=='SUBMITTED'
    missed=rows_for(peer,eid);assert len(missed)==1 and missed[0]['title']=='Viva session timed out'
    assert missed[0]['viva_timed_out'] and state_for(peer,cid,eid)['availability']=='TIMED_OUT'
    assert good(peer.get('/api/notifications'))[0]['id']==missed[0]['id']
    good(peer.post(f"/api/notifications/{missed[0]['id']}/read"))
    assert rows_for(peer,eid)[0]['read']
    assert peer.post(f'/api/vivas/{eid}/start').status_code==409
    assert peer.get(f"/api/oral-sessions/{session['id']}").status_code==404


def test_unstarted_expired_targeted_viva_and_upcoming(clients):
    t,s,cid,rid,_=course_flow(clients,*MATERIALS[2]);peer,pu=clients('ahmed@campuspath.demo')
    with SessionLocal() as db:code=db.get(Course,cid).enrollment_code
    good(peer.post('/api/courses/join',json={'code':code}))
    upcoming=create_exam(t,cid,rid,starts=(now()+timedelta(hours=2)).isoformat(),ends=(now()+timedelta(hours=3)).isoformat(),student_ids=[pu['id']]);eid=upcoming['id']
    assert rows_for(s,eid)==[] and all(x['id']!=eid for x in good(s.get(f'/api/courses/{cid}/vivas')))
    assert state_for(peer,cid,eid)['availability']=='UPCOMING'
    assert peer.post(f'/api/vivas/{eid}/start').status_code==409
    with SessionLocal() as db:
        ex=db.get(VivaExam,eid);ex.config={**ex.config,'starts':(now()-timedelta(hours=2)).isoformat(),'ends':(now()-timedelta(hours=1)).isoformat()};db.commit()
    expired=rows_for(peer,eid);assert len(expired)==1 and expired[0]['viva_timed_out']
    assert rows_for(peer,eid)==expired and rows_for(s,eid)==[]


def test_active_viva_timeout_uses_existing_auto_submission(clients):
    from app.api import formal_viva as formal
    t,s,cid,rid,_=course_flow(clients,*MATERIALS[2]);ex=create_exam(t,cid,rid);eid=ex['id']
    session=good(s.post(f'/api/vivas/{eid}/start'));sid=session['id']
    good(s.put(f'/api/oral-sessions/{sid}/draft',json={'turn':0,'revision':1,'transcript':'Saved answer before timeout.'}))
    with SessionLocal() as db:
        row=db.get(OralSession,sid);deadline=now()-timedelta(seconds=1);row.expires=deadline;row.next_prompt={**row.next_prompt,'deadline':deadline.isoformat()};db.commit()
    assert state_for(s,cid,eid)['availability']=='CLOSING' and rows_for(s,eid)==[]
    formal.collect_due_vivas()
    assert state_for(s,cid,eid)['availability']=='SUBMITTED' and rows_for(s,eid)==[]
    assert good(s.get(f'/api/oral-sessions/{sid}'))['status']=='SUBMITTED'
    review=good(t.get(f'/api/courses/{cid}/oral-review'))[0]
    assert review['responses'][0]['transcript']=='Saved answer before timeout.'
