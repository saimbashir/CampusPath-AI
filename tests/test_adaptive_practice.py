"""Evidence-driven personal revision, with no grade disclosure."""
from datetime import timedelta
from app.db import SessionLocal
from app.models import Course,VivaQuestion,QuizRun,Assignment,Submission,VivaSession,VivaTurn,Topic,now
from app.services.materials import resolve
from app.services.adaptive_practice import focus_sources
from tests.test_universal_viva import course_flow,create_exam,MATERIALS
from tests.test_workflows import good


def test_adaptive_practice_uses_only_own_finalized_viva(clients,monkeypatch):
    t,s,cid,rid,_=course_flow(clients,*MATERIALS[2]);peer,pu=clients('ahmed@campuspath.demo')
    with SessionLocal() as db:code=db.get(Course,cid).enrollment_code
    good(peer.post('/api/courses/join',json={'code':code}))
    ex=create_exam(t,cid,rid);session=good(s.post(f"/api/vivas/{ex['id']}/start"));qid=session['question']['id']
    good(s.post(f"/api/oral-sessions/{session['id']}/answer",json={'turn':0,'transcript':'Sample incomplete answer.'}))
    good(t.put(f"/api/oral-sessions/{session['id']}/questions/{qid}/review",json={'marks':1,'feedback':'PRIVATE TEACHER FEEDBACK'}))
    sid=good(s.get('/api/auth/me'))['user']['id']
    with SessionLocal() as db:
        all_ids={x['id'] for x in resolve(db,cid,{})};cited={x['id'] for x in db.get(VivaQuestion,qid).content['sources']}
        assert cited and cited<all_ids
        assert not focus_sources(db,sid,cid,resolve(db,cid,{}))[1]
    good(t.post(f"/api/oral-sessions/{session['id']}/finalize"))
    calls=[]
    async def viva_gen(evidence,count,language,difficulty):
        calls.append({x['id'] for x in evidence});return [{'prompt':'Explain reliable delivery.','style':'Definition','sources':[evidence[0]],'language':language,'provider':'TEST'}]
    async def quiz_gen(evidence,count,difficulty):
        calls.append({x['id'] for x in evidence});return [{'prompt':'Which concept is described?','options':['A','B','C','D'],'correct':0,'explanation':'Source-supported test','difficulty':1,'bloom':'Remember','topic':'TCP','sources':[{'id':evidence[0]['id'],'filename':evidence[0]['filename'],'location':evidence[0]['location']}]}],'TEST'
    monkeypatch.setattr('app.api.viva.material_questions',viva_gen);monkeypatch.setattr('app.ai.practice_quiz.build_questions',quiz_gen)
    params={'material_based':True,'focus_revision':True,'count':1}
    own=good(s.post(f'/api/courses/{cid}/viva/start',json=params));assert own['revision_focused'] and calls[-1]==cited
    assert 'PRIVATE TEACHER FEEDBACK' not in str(own) and 'confirmed_marks' not in own
    q=good(s.post(f'/api/courses/{cid}/quiz',json=params),201);assert q['revision_focused'] and calls[-1]==cited
    other=good(peer.post(f'/api/courses/{cid}/viva/start',json=params));assert not other['revision_focused'] and calls[-1]==all_ids
    otherq=good(peer.post(f'/api/courses/{cid}/quiz',json=params),201);assert not otherq['revision_focused'] and calls[-1]==all_ids
    manual=good(s.post(f'/api/courses/{cid}/viva/start',json={**params,'chapters':['3']}));assert not manual['revision_focused'] and calls[-1].isdisjoint(cited)
    optout=good(s.post(f'/api/courses/{cid}/quiz',json={**params,'focus_revision':False}),201);assert not optout['revision_focused'] and calls[-1]==all_ids
    mock=good(s.post(f'/api/courses/{cid}/quiz',json={**params,'mode':'mock'}),201);assert not mock['revision_focused'] and calls[-1]==all_ids
    assert peer.get(f"/api/viva/{own['id']}").status_code==404
    assert peer.get(f"/api/quiz/{q['id']}").status_code==404


def test_latest_practice_and_linked_assignment(clients):
    t,s,cid,rid,_=course_flow(clients,*MATERIALS[2]);sid=good(s.get('/api/auth/me'))['user']['id'];peer,pu=clients('ahmed@campuspath.demo')
    with SessionLocal() as db:
        evidence=resolve(db,cid,{});one,two=evidence[:2];stamp=now()-timedelta(days=2)
        a=Assignment(course_id=cid,title='Mapped work',instructions='Review',rubric='Review',due=now(),source_ids=[one['id']]);db.add(a);db.flush();db.add(Submission(assignment_id=a.id,student_id=sid,text='Sample',grade=40,feedback='Private',created=stamp))
        q={'correct':0,'sources':[{'id':two['id']}]}
        def quiz(choice,at):
            db.add(QuizRun(student_id=sid,course_id=cid,mode='adaptive',settings={'practice_questions':[q],'practice_answers':{'0':choice}},question_ids=[-1],cursor=1,finished=True,question_started=at,created=at,expires=at+timedelta(minutes=10)))
        quiz(1,stamp+timedelta(hours=1));db.commit()
        rows,focused=focus_sources(db,sid,cid,evidence);assert focused and {x['id'] for x in rows}=={one['id'],two['id']}
        assert not focus_sources(db,pu['id'],cid,evidence)[1]
        quiz(0,now());db.commit();rows,focused=focus_sources(db,sid,cid,evidence);assert focused and [x['id'] for x in rows]==[one['id']]


def test_private_viva_scoring_updates_revision_not_failed_evaluation(clients):
    t,s,cid,rid,_=course_flow(clients,*MATERIALS[2]);sid=good(s.get('/api/auth/me'))['user']['id']
    with SessionLocal() as db:
        from sqlalchemy import select
        evidence=resolve(db,cid,{});one=evidence[0];topic=db.scalar(select(Topic).where(Topic.course_id==cid));stamp=now()-timedelta(days=1)
        def turn(provider,score,at):
            v=VivaSession(student_id=sid,course_id=cid,topic_ids=[{'sources':[one]}],cursor=1,created=at,expires=at+timedelta(hours=1));db.add(v);db.flush()
            db.add(VivaTurn(session_id=v.id,topic_id=topic.id,turn_index=0,prompt='Sample',answer='Sample',provider=provider,proposed_score=score,evaluation={},created=at));db.commit()
        turn('PRACTICE FALLBACK',None,stamp);assert not focus_sources(db,sid,cid,evidence)[1]
        turn('AI PRACTICE',35,stamp+timedelta(hours=1));rows,focused=focus_sources(db,sid,cid,evidence);assert focused and [x['id'] for x in rows]==[one['id']]
        turn('AI PRACTICE',90,now());assert not focus_sources(db,sid,cid,evidence)[1]
