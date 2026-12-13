from fastapi import APIRouter,Depends,HTTPException,UploadFile,File
from fastapi.responses import Response
from sqlalchemy import select,or_,case
from app.db import get_db
from app.models import StudyPlan,StudyTask,Notification,Session,Enrollment,User,now
from app.schemas import PlanInput,TaskState,ProfileUpdate,PasswordChange
from app.auth.security import current_user,role,course_access,check_password,hasher,audit,teacher_courses
from app.services.planning import create_plan,serialize_plan,reschedule
from app.services.notifications import refresh,VIVA_REMINDER_PREFIXES
router=APIRouter(prefix='/api')
@router.get('/courses/{cid}/planner')
def read_plan(cid:int,user=Depends(current_user),db=Depends(get_db)):
    role(user,'student');course_access(db,user,cid)
    p=db.scalar(select(StudyPlan).where(StudyPlan.student_id==user.id,StudyPlan.course_id==cid,StudyPlan.active.is_(True)).order_by(StudyPlan.id.desc()))
    return serialize_plan(db,p)
@router.post('/courses/{cid}/planner/reschedule')
def move_plan(cid:int,user=Depends(current_user),db=Depends(get_db)):
    role(user,'student');course_access(db,user,cid)
    p=db.scalar(select(StudyPlan).where(StudyPlan.student_id==user.id,StudyPlan.course_id==cid,StudyPlan.active.is_(True)).order_by(StudyPlan.id.desc()))
    if not p:raise HTTPException(404,'Create a study plan first.')
    return reschedule(db,p)
@router.post('/study-tasks/{tid}')
def set_task(tid:int,data:TaskState,user=Depends(current_user),db=Depends(get_db)):
    role(user,'student');t=db.get(StudyTask,tid);p=db.get(StudyPlan,t.plan_id) if t else None
    if not p or p.student_id!=user.id or not p.active:raise HTTPException(404,'Study task not found.')
    course_access(db,user,p.course_id);t.status=data.status;t.completed=now() if data.status=='done' else None;db.commit()
    return {'ok':True,'message':'Study activity updated. Assessment evidence determines mastery.'}
@router.get('/notifications')
def notifications(user=Depends(current_user),db=Depends(get_db)):
    visible_viva_keys=refresh(db,user)
    query=select(Notification).where(Notification.user_id==user.id)
    if user.role!='admin':
        accessible=teacher_courses(user) if user.role=='teacher' else select(Enrollment.course_id).where(Enrollment.student_id==user.id)
        query=query.where(Notification.course_id.is_(None)|Notification.course_id.in_(accessible))
    if user.role=='teacher':query=query.where(Notification.target!='viva-review',~Notification.event_key.startswith('viva:'))
    ordering=[Notification.read.asc(),Notification.created.desc(),Notification.id.desc()]
    if user.role=='student':
        # Hide stale reminders before applying the inbox limit, including read reminders.
        is_viva_reminder=or_(*(Notification.event_key.startswith(prefix) for prefix in VIVA_REMINDER_PREFIXES))
        query=query.where(or_(~is_viva_reminder,Notification.event_key.in_(visible_viva_keys)))
        ordering.insert(0,case((Notification.event_key.startswith('viva-timeout:'),0),else_=1))
    rows=db.scalars(query.order_by(*ordering).limit(100)).all()
    result=[]
    for n in rows:
        row={'id':n.id,'course_id':n.course_id,'title':n.title,'message':('Your assigned assessment has been reviewed. Contact your teacher for feedback.' if user.role=='student' and n.event_key.startswith('grade:') else n.message),'target':n.target,'read':n.read,'created':n.created}
        if user.role=='student' and n.event_key.startswith(VIVA_REMINDER_PREFIXES):
            row['viva_id']=int(n.event_key.rsplit(':',1)[1]);row['viva_timed_out']=n.event_key.startswith('viva-timeout:')
        result.append(row)
    return result
@router.post('/notifications/{nid}/read')
def read_notification(nid:int,user=Depends(current_user),db=Depends(get_db)):
    n=db.get(Notification,nid)
    if not n or n.user_id!=user.id:raise HTTPException(404,'Notification not found.')
    n.read=True;db.commit();return {'ok':True}
@router.put('/profile')
def profile(data:ProfileUpdate,user=Depends(current_user),db=Depends(get_db)):
    user=db.scalar(select(User).where(User.id==user.id).with_for_update().execution_options(populate_existing=True))
    user.name=data.name;user.profile={**(user.profile or {}),**data.model_dump(exclude={'name'})};db.commit()
    from app.api.auth import public
    return {'user':public(user)}
# Store only a small, metadata-free re-encoded photo in the existing private profile JSON.
# The endpoint is owner-only; no public image gallery, external storage, or AI processing.
@router.post('/profile/photo')
def upload_photo(file:UploadFile=File(...),user=Depends(current_user),db=Depends(get_db)):
    from PIL import Image,ImageOps,UnidentifiedImageError
    from io import BytesIO
    import base64,secrets
    raw=file.file.read(2*1024*1024+1)
    if len(raw)>2*1024*1024:raise HTTPException(413,'Choose an image no larger than 2 MiB.')
    try:
        with Image.open(BytesIO(raw),formats=['JPEG','PNG','WEBP']) as img:
            if img.width*img.height>12_000_000 or img.width<16 or img.height<16 or getattr(img,'n_frames',1)!=1:
                raise ValueError('Unsupported image dimensions or animation')
            img.load()
            img=ImageOps.exif_transpose(img).convert('RGBA')
            img=ImageOps.fit(img,(256,256),method=Image.Resampling.LANCZOS)
            flat=Image.new('RGB',img.size,(248,243,237));flat.paste(img,mask=img.getchannel('A'))
            out=BytesIO();flat.save(out,format='JPEG',quality=85,optimize=True)
    except (UnidentifiedImageError,OSError,ValueError,Image.DecompressionBombError):
        raise HTTPException(422,'Choose a valid, non-animated JPG, PNG or WebP image, up to 12 megapixels.')
    user=db.scalar(select(User).where(User.id==user.id).with_for_update().execution_options(populate_existing=True))
    user.profile={**(user.profile or {}),'_private_photo':{'version':secrets.token_hex(12),'jpeg':base64.b64encode(out.getvalue()).decode('ascii')}}
    db.commit()
    from app.api.auth import public
    return {'user':public(user)}

@router.get('/profile/photo/{uid}')
def read_photo(uid:int,user=Depends(current_user)):
    import base64
    if uid!=user.id:raise HTTPException(404,'Photo not found.')
    photo=(user.profile or {}).get('_private_photo')
    if not photo:raise HTTPException(404,'Photo not found.')
    return Response(base64.b64decode(photo['jpeg']),media_type='image/jpeg',headers={'Cache-Control':'private, no-store'})

@router.delete('/profile/photo')
def remove_photo(user=Depends(current_user),db=Depends(get_db)):
    user=db.scalar(select(User).where(User.id==user.id).with_for_update().execution_options(populate_existing=True))
    profile=dict(user.profile or {});profile.pop('_private_photo',None);user.profile=profile;db.commit()
    from app.api.auth import public
    return {'user':public(user)}

@router.post('/profile/password')
def password(data:PasswordChange,user=Depends(current_user),db=Depends(get_db)):
    from sqlalchemy import delete
    if not check_password(user.password,data.old_password):raise HTTPException(403,'Current password is incorrect.')
    user.password=hasher.hash(data.new_password);db.execute(delete(Session).where(Session.user_id==user.id));audit(db,user,'password changed','own account');db.commit()
    return {'message':'Password changed. Sign in again on each device.'}
