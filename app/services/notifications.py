from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from datetime import datetime,timedelta,timezone
from app.models import Notification,Enrollment,Revision,Topic,Assignment,Submission,Question,Course,Resource,VivaExam,OralSession,now
from app.auth.security import teacher_courses

def notify(db,uid,cid,key,title,message,target):
    if db.scalar(select(Notification.id).where(Notification.user_id==uid,Notification.event_key==key)):return
    try:
        with db.begin_nested():db.add(Notification(user_id=uid,course_id=cid,event_key=key,title=title,message=message,target=target))
    except IntegrityError:pass

def notify_course(db,cid,key,title,message,target,student_ids=None):
    recipients=select(Enrollment.student_id).where(Enrollment.course_id==cid)
    if student_ids:recipients=recipients.where(Enrollment.student_id.in_(student_ids))
    for uid in db.scalars(recipients).all():notify(db,uid,cid,key,title,message,target)

def material_event(course_name,resource):
    if resource.status=='processing':return f'material-uploaded:{resource.id}','New course material uploaded',f'{course_name}: {resource.filename} is uploaded and being indexed.'
    if resource.status=='failed':return f'material-failed:{resource.id}','Course material indexing issue',f'{course_name}: {resource.filename} is available as a file; indexed text is unavailable.'
    return f'material:{resource.id}','New course material',f'{course_name}: {resource.filename} is ready to read. Open Materials to access the file.'

def notify_material(db,resource):
    if resource.owner_id is not None or resource.kind!='COURSE MATERIAL':return
    course=db.get(Course,resource.course_id)
    if course:
        key,title,message=material_event(course.name,resource)
        notify_course(db,course.id,key,title,message,'materials')

def notify_assignment(db,assignment):
    course=db.get(Course,assignment.course_id)
    due=assignment.due.strftime('%Y-%m-%d %H:%M UTC')
    notify_course(db,course.id,f'assignment-new:{assignment.id}','New assignment',f'{course.name}: {assignment.title}. Due {due}.','assignments')

def notify_published_viva(db,exam):
    course=db.get(Course,exam.course_id);cfg=exam.config or {}
    starts,ends=_utc(cfg.get('starts')),_utc(cfg.get('ends'))
    window=(' Opens '+starts.strftime('%Y-%m-%d %H:%M UTC')+'.' if starts else '')+(' Due '+ends.strftime('%Y-%m-%d %H:%M UTC')+'.' if ends else '')
    notify_course(db,course.id,f'viva-published:{exam.id}','New assigned viva',f'{course.name}: {exam.title}.{window}','formal-viva',cfg.get('student_ids'))

def _utc(value):
    if not value:return None
    try:
        dt=datetime.fromisoformat(value.replace('Z','+00:00')) if isinstance(value,str) else value
        return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt
    except (ValueError,TypeError,AttributeError):return None


def assigned_viva_state(exam,session,current):
    """Student-specific availability; never disclose the teacher review state."""
    if session is not None:
        if session.status!='IN_PROGRESS':return 'SUBMITTED'
        return 'CLOSING' if session.expires<=current else 'IN_PROGRESS'
    config=exam.config or {}
    ends,starts=_utc(config.get('ends')),_utc(config.get('starts'))
    if ends and ends<=current:return 'TIMED_OUT'
    if starts and starts>current:return 'UPCOMING'
    return 'AVAILABLE'

VIVA_REMINDER_PREFIXES=('viva-published:','viva-due:','viva-timeout:')

def refresh_course_updates(db,user,cids):
    """Discover durable inbox events on the next inbox check, including for late joiners.
    Only enrolled-course teacher resources, visible assignments and published assigned vivas.
    No private uploads, drafts or other students' assessments are disclosed.
    """
    if not cids:return set()
    known=set(db.scalars(select(Notification.event_key).where(Notification.user_id==user.id)))
    def add(cid,key,title,message,target):
        if key not in known:
            notify(db,user.id,cid,key,title,message,target)
            known.add(key)
    current=now()
    for resource,course_name in db.execute(select(Resource,Course.name).join(Course,Course.id==Resource.course_id).where(Resource.course_id.in_(cids),Resource.owner_id.is_(None),Resource.kind=='COURSE MATERIAL')):
        key,title,message=material_event(course_name,resource)
        add(resource.course_id,key,title,message,'materials')
    submitted=set(db.scalars(select(Submission.assignment_id).where(Submission.student_id==user.id)))
    for a,course_name,material_only in db.execute(select(Assignment,Course.name,Course.material_only).join(Course,Course.id==Assignment.course_id).where(Assignment.course_id.in_(cids),Assignment.due>=current)):
        if a.id in submitted or (material_only and not a.source_ids):continue
        due=a.due.strftime('%Y-%m-%d %H:%M UTC')
        add(a.course_id,f'assignment-new:{a.id}','New assignment',f'{course_name}: {a.title}. Due {due}.','assignments')
        if a.due<=current+timedelta(days=3):
            add(a.course_id,f'assignment:{a.id}','Assignment due soon',f'{course_name}: {a.title} is due {due}.','assignments')
    sessions={session.viva_id:session for session in db.scalars(select(OralSession).join(VivaExam,VivaExam.id==OralSession.viva_id).where(OralSession.student_id==user.id,VivaExam.course_id.in_(cids)))}
    visible_viva_keys=set()
    for ex,course_name in db.execute(select(VivaExam,Course.name).join(Course,Course.id==VivaExam.course_id).where(VivaExam.course_id.in_(cids),VivaExam.status=='PUBLISHED')):
        cfg=ex.config or {};assigned=cfg.get('student_ids') or []
        if assigned and user.id not in assigned:continue
        status=assigned_viva_state(ex,sessions.get(ex.id),current)
        if status in ('SUBMITTED','CLOSING'):continue
        starts,ends=_utc(cfg.get('starts')),_utc(cfg.get('ends'))
        if status=='TIMED_OUT':
            key=f'viva-timeout:{ex.id}'
            visible_viva_keys.add(key)
            add(ex.course_id,key,'Viva session timed out',f'{course_name}: {ex.title} closed {ends.strftime("%Y-%m-%d %H:%M UTC")}. No viva was started before the deadline.','formal-viva')
            continue
        visible_viva_keys.add(f'viva-published:{ex.id}')
        window=(' Opens '+starts.strftime('%Y-%m-%d %H:%M UTC')+'.' if starts else '')+(' Due '+ends.strftime('%Y-%m-%d %H:%M UTC')+'.' if ends else '')
        add(ex.course_id,f'viva-published:{ex.id}','New assigned viva',f'{course_name}: {ex.title}.{window}','formal-viva')
        if ends and ends<=current+timedelta(days=1):
            visible_viva_keys.add(f'viva-due:{ex.id}')
            add(ex.course_id,f'viva-due:{ex.id}','Viva due soon',f'{course_name}: {ex.title} closes {ends.strftime("%Y-%m-%d %H:%M UTC")}.','formal-viva')

    return visible_viva_keys

def refresh(db,user):
    visible_viva_keys=set()
    if user.role=='student':
        cids=list(db.scalars(select(Enrollment.course_id).where(Enrollment.student_id==user.id)))
        due=db.execute(select(Revision,Topic).join(Topic,Revision.topic_id==Topic.id).where(Revision.student_id==user.id,Topic.course_id.in_(cids),Revision.done.is_(False),Revision.due<=now()+timedelta(days=1))).all()
        for r,t in due:notify(db,user.id,t.course_id,f'review:{r.id}:{r.due.isoformat()}',f'Review {t.name}','A scheduled revision is due within one day or is overdue.','planner')
        visible_viva_keys=refresh_course_updates(db,user,cids)
    elif user.role=='teacher':
        for q in db.scalars(select(Question).where(Question.course_id.in_(teacher_courses(user)),Question.approved.is_(False))):
            notify(db,user.id,q.course_id,f'question:{q.id}','Question awaiting review',q.prompt[:180],'questions')
        from app.models import OralSession,VivaExam
        for session,exam in db.execute(select(OralSession,VivaExam).join(VivaExam,VivaExam.id==OralSession.viva_id).where(VivaExam.course_id.in_(teacher_courses(user)),OralSession.status=='TEACHER_REVIEW_REQUIRED')):
            notify(db,user.id,exam.course_id,f'oral-review:{session.id}','Viva ready for marking',exam.title+' has a submitted session awaiting confirmation.','oral-review')
    db.commit()
    return visible_viva_keys
