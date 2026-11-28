"""Fictional students: durable grading retry and owner-only photos."""
from io import BytesIO
from PIL import Image
from fastapi.testclient import TestClient
from app.main import app
from app.db import SessionLocal
from app.models import OralSession,Notification
from app.ai import grounded
from app.api import formal_viva as formal
from tests.test_universal_viva import course_flow,create_exam,MATERIALS
from tests.test_workflows import good


def test_failed_grading_can_retry_saved_answer_and_receipt_stays_private(clients,monkeypatch):
    t,s,cid,rid,_=course_flow(clients,*MATERIALS[2]);ex=create_exam(t,cid,rid)
    outsider,_=clients('other@campuspath.demo')
    async def fail(*args):raise TimeoutError()
    monkeypatch.setattr(grounded,'evaluate',fail)
    session=good(s.post(f"/api/vivas/{ex['id']}/start"));sid=session['id'];qid=session['question']['id']
    receipt=good(s.post(f'/api/oral-sessions/{sid}/answer',json={'turn':0,'transcript':'Test answer about ordered delivery.'}))
    assert receipt['status']=='SUBMITTED' and receipt['responses']==[] and receipt['submitted_count']==1
    before=good(t.get(f'/api/courses/{cid}/oral-review'))[0]
    r=before['responses'][0];assert r['provider']=='PROVIDER FALLBACK' and r['proposed_marks'] is None
    assert r['evaluation']['failure_reason']=='Evaluation timed out.'
    assert r['transcript']=='Test answer about ordered delivery.'
    path=f'/api/oral-sessions/{sid}/questions/{qid}/retry-evaluation'
    assert s.post(path).status_code==404 and outsider.post(path).status_code==404
    observed=[]
    async def success(q,transcript,history,rubric,sources):
        observed.append(transcript)
        return {'marks':4,'confidence':.9,'correctness':'partially_correct','feedback':'Explain sequence numbers.','correct_points':['Ordered delivery'],'incorrect_points':['One incorrect term'],'missing_points':['Sequence numbers'],'misconceptions':[],'scoring':[]},'AI PROVISIONAL'
    monkeypatch.setattr(grounded,'evaluate',success)
    assert formal.EVALUATION_SECONDS==120
    assert good(t.post(path))['queued']
    after=good(t.get(f'/api/courses/{cid}/oral-review'))[0]
    assert observed==[r['transcript']] and after['responses'][0]['id']==r['id']
    assert after['ai_proposed_marks']==4 and after['responses'][0]['evaluation']['missing_points']==['Sequence numbers']
    assert t.post(path).status_code==409
    good(t.put(f'/api/oral-sessions/{sid}/questions/{qid}/review',json={'marks':4,'feedback':'Teacher-only feedback'}))
    final=good(t.post(f'/api/oral-sessions/{sid}/finalize'));assert final['confirmed_marks']==4
    assert t.post(path).status_code==409
    student=good(s.get(f'/api/oral-sessions/{sid}'))
    assert student==receipt
    assert good(s.get(f'/api/courses/{cid}/oral-history'))[0]==receipt
    with SessionLocal() as db:
        uid=db.get(OralSession,sid).student_id
        db.add(Notification(user_id=uid,course_id=cid,event_key=f'oral-final:{sid}',title='Old graded result',message='Private marks',target='formal-viva'));db.commit()
    assert not any(n['title']=='Old graded result' for n in good(s.get('/api/notifications')))


def image_bytes():
    b=BytesIO();Image.new('RGB',(500,300),'orange').save(b,'PNG');return b.getvalue()


def test_profile_photo_private_persistent_and_removable(clients):
    s,u=clients('saim@campuspath.demo');peer,v=clients('ahmed@campuspath.demo');t,_=clients('teacher@campuspath.demo')
    path=f"/api/profile/photo/{u['id']}"
    assert s.get(path).status_code==404 and TestClient(app).get(path).status_code==401
    uploaded=good(s.post('/api/profile/photo',files={'file':('avatar.png',image_bytes(),'image/png')}))['user']
    assert uploaded['photo_version'] and '_private_photo' not in uploaded['profile']
    resp=s.get(path);assert resp.status_code==200 and resp.headers['content-type']=='image/jpeg' and 'no-store' in resp.headers['cache-control']
    with Image.open(BytesIO(resp.content)) as img:assert img.size==(256,256) and not img.getexif()
    assert peer.get(path).status_code==404 and t.get(path).status_code==404
    assert good(peer.get('/api/auth/me'))['user']['photo_version'] is None
    changed=good(s.put('/api/profile',json={'name':'Profile Test','department':'Software Engineering'}))['user']
    assert changed['photo_version']==uploaded['photo_version']
    again,_=clients('saim@campuspath.demo');assert good(again.get('/api/auth/me'))['user']['photo_version']==uploaded['photo_version']
    assert again.get(path).content==resp.content
    assert again.post('/api/profile/photo',files={'file':('bad.png',b'not an image','image/png')}).status_code==422
    assert again.post('/api/profile/photo',files={'file':('large.png',b'x'*(2*1024*1024+1),'image/png')}).status_code==413
    assert again.delete('/api/profile/photo',headers={'X-CSRF-Token':'invalid'}).status_code==403
    removed=good(again.delete('/api/profile/photo'))['user'];assert removed['photo_version'] is None and again.get(path).status_code==404
    assert removed['name']=='Profile Test'
