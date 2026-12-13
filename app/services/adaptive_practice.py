"""Select revision sources using only the learner's own observed work.

Official marks stay server-side. This module never returns grades, assessment
questions, teacher feedback, or student answers to a generator or client.
"""
from collections import defaultdict
from math import isfinite
from sqlalchemy import select
from app.models import (Topic, QuizRun, Answer, Question, VivaSession, VivaTurn,
                        VivaExam, VivaQuestion, OralSession, OralReview, Assignment, Submission)


def focus_sources(db, sid, cid, evidence):
    """Use latest observed session average per currently authorized source.

    Only finalized assigned grades and actually scored private answers count.
    No estimate is made for unassessed material or a failed AI evaluation.
    A low assignment grade is evidence about its linked scope, not a diagnosis
    of every concept. Explicit manual scope is always respected by intersection.
    """
    allowed={s['id'] for s in evidence}
    links={t.id: set((t.structure or {}).get('source_ids') or []) & allowed
           for t in db.scalars(select(Topic).where(Topic.course_id==cid))
           if not (t.structure or {}).get('practice_anchor')}
    events=defaultdict(list)
    def add(key, stamp, ids, score):
        if not isinstance(score,(int,float)) or not isfinite(score) or not 0<=score<=100 or stamp is None:return
        for source_id in set(ids or []) & allowed:
            events[(source_id,key)].append((stamp,float(score)))
    def ids_of(sources):return [s['id'] for s in sources or [] if isinstance(s,dict) and isinstance(s.get('id'),int)]
    # Teacher-confirmed, finalized oral assessments; never expose the score.
    for review,q,session in db.execute(select(OralReview,VivaQuestion,OralSession)
            .join(OralSession,OralSession.id==OralReview.session_id)
            .join(VivaExam,VivaExam.id==OralSession.viva_id)
            .join(VivaQuestion,VivaQuestion.id==OralReview.question_id)
            .where(OralSession.student_id==sid,VivaExam.course_id==cid,
                   VivaQuestion.viva_id==VivaExam.id,OralSession.status=='FINALIZED',
                   OralReview.finalized.is_(True),OralReview.flagged.is_(False),VivaQuestion.marks>0)
            .order_by(OralReview.created.desc()).limit(500)):
        cited=ids_of((q.content or {}).get('sources'))
        add(('oral',session.id),review.created,cited or links.get(q.topic_id,[]),100*review.marks/q.marks)
    for submission,assignment in db.execute(select(Submission,Assignment).join(Assignment,Assignment.id==Submission.assignment_id)
            .where(Submission.student_id==sid,Assignment.course_id==cid,Submission.grade.is_not(None))
            .order_by(Submission.created.desc()).limit(100)):
        add(('assignment',submission.id),submission.created,assignment.source_ids,submission.grade)
    # Private quiz history, both bank and generated questions.
    for a,q,run in db.execute(select(Answer,Question,QuizRun).join(Question,Question.id==Answer.question_id)
            .join(QuizRun,QuizRun.id==Answer.run_id).where(Answer.student_id==sid,QuizRun.student_id==sid,
                QuizRun.course_id==cid,Question.course_id==cid,QuizRun.finished.is_(True))
            .order_by(Answer.created.desc()).limit(500)):
        add(('quiz',run.id),a.created,q.source_ids or links.get(q.topic_id,[]),100*int(a.correct))
    for run in db.scalars(select(QuizRun).where(QuizRun.student_id==sid,QuizRun.course_id==cid,QuizRun.finished.is_(True)).order_by(QuizRun.id.desc()).limit(100)):
        cfg=run.settings or {}; questions=cfg.get('practice_questions') or []
        for i,choice in (cfg.get('practice_answers') or {}).items():
            if not str(i).isdigit() or not 0<=int(i)<len(questions):continue
            q=questions[int(i)]
            add(('quiz',run.id),run.question_started or run.created,ids_of(q.get('sources')),100*int(choice==q.get('correct')))
    for turn,session in db.execute(select(VivaTurn,VivaSession).join(VivaSession,VivaSession.id==VivaTurn.session_id)
            .where(VivaSession.student_id==sid,VivaSession.course_id==cid,VivaTurn.proposed_score.is_not(None))
            .order_by(VivaTurn.created.desc()).limit(500)):
        if turn.provider not in ('AI PRACTICE',):continue
        items=session.topic_ids or [];item=items[turn.turn_index] if 0<=turn.turn_index<len(items) else None
        sources=ids_of(item.get('sources')) if isinstance(item,dict) else []
        add(('viva',session.id),turn.created,sources or links.get(turn.topic_id,[]),turn.proposed_score)
    latest={}
    for (source,key), observations in events.items():
        stamp=max(t for t,_ in observations);score=sum(v for _,v in observations)/len(observations)
        # At equal timestamps prefer conservative evidence, deterministically.
        if source not in latest or (stamp,-score)>(latest[source][0],-latest[source][1]):latest[source]=(stamp,score)
    weak={i for i,(_,score) in latest.items() if score<70}
    if not weak:return evidence,False
    # Keep the source order for the existing generators, never broaden a manual filter.
    return [s for s in evidence if s['id'] in weak],True
