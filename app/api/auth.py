import os, secrets, smtplib, ssl, hmac, hashlib
from email.message import EmailMessage
from datetime import timedelta
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select, update, delete
from sqlalchemy.exc import IntegrityError
from app.db import get_db
from app.models import User, Session, TeacherKey, ResetToken, EmailVerification, LoginThrottle, now
from app.schemas import Login, Register, EmailInput, VerifyRegistration, ResetInput
from app.auth.security import current_user, hasher, check_password, digest, DUMMY, throttle, audit
from app.config import COOKIE_SECURE, SESSION_HOURS
router=APIRouter(prefix='/api/auth')
def public(user):
    profile=dict(user.profile or {});photo=profile.pop('_private_photo',None)
    return dict(id=user.id,name=user.name,email=user.email,university_id=user.university_id,role=user.role,profile=profile,photo_version=photo.get('version') if isinstance(photo,dict) else None)
def teacher_self_registration_enabled():
    configured=os.getenv('ALLOW_SELF_REGISTER_TEACHERS')
    if configured is not None and configured.strip():
        return configured.strip().lower()=='true'
    return True

def email_delivery_ready():
    return bool(os.getenv('SMTP_HOST','').strip() and os.getenv('SMTP_FROM','').strip() and
                (not os.getenv('SMTP_USER') or os.getenv('SMTP_PASSWORD')))

def registration_email_ready():
    return email_delivery_ready() and bool(os.getenv('EMAIL_VERIFICATION_PEPPER') or os.getenv('SMTP_PASSWORD'))

def unverified_registration_enabled():
    """Allow signup without email delivery unless an operator explicitly disables it."""
    configured=os.getenv('ALLOW_UNVERIFIED_REGISTRATION')
    if configured is not None and configured.strip():
        return configured.strip().lower()=='true'
    return True

def verification_digest(email,code):
    pepper=os.getenv('EMAIL_VERIFICATION_PEPPER') or os.getenv('SMTP_PASSWORD')
    if not pepper:raise HTTPException(503,'Set SMTP credentials or EMAIL_VERIFICATION_PEPPER before enabling account verification.')
    value=f'campuspath-registration:{email}:{code}'.encode()
    return hmac.new(pepper.encode(),value,hashlib.sha256).hexdigest()

def send_email(recipient,subject,body):
    host=os.getenv('SMTP_HOST','').strip();sender=os.getenv('SMTP_FROM','').strip()
    username=os.getenv('SMTP_USER','').strip();password=os.getenv('SMTP_PASSWORD','')
    if not host or not sender or (username and not password):
        raise HTTPException(503,'Email delivery is not configured. Ask the administrator to set up SMTP.')
    message=EmailMessage();message['Subject']=subject;message['From']=sender;message['To']=recipient;message.set_content(body)
    try:
        with smtplib.SMTP(host,int(os.getenv('SMTP_PORT','587')),timeout=12) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            if username:smtp.login(username,password)
            smtp.send_message(message)
    except Exception:
        raise HTTPException(503,'Email delivery is temporarily unavailable. Try again shortly.')

def new_verification_code():
    return f'{secrets.randbelow(100_000_000):08d}'

@router.post('/register',status_code=202)
def register(data:Register,request:Request,response:Response,db=Depends(get_db)):
    throttle(db,'register:'+request.client.host,20)
    throttle(db,'verification-send:'+data.email,3)
    email_ready=registration_email_ready()
    if not email_ready and not unverified_registration_enabled():
        raise HTTPException(503,'Email verification is not configured. Ask the administrator to set up SMTP or enable unverified registration for this demo.')
    stamp=now()
    db.execute(delete(EmailVerification).where(EmailVerification.expires<=stamp-timedelta(days=1)))
    if db.scalar(select(User.id).where((User.email==data.email)|(User.university_id==data.university_id))):
        raise HTTPException(409,'Email or university ID is already registered.')
    other_pending=db.scalar(select(EmailVerification.email).where(EmailVerification.university_id==data.university_id,EmailVerification.email!=data.email))
    if other_pending:raise HTTPException(409,'This university ID is already being verified with another email address.')
    teacher_key_digest=None
    if data.role=='teacher' and (data.teacher_key or not teacher_self_registration_enabled()):
        teacher_key_digest=digest(data.teacher_key)
        invite=db.scalar(select(TeacherKey.id).where(TeacherKey.digest==teacher_key_digest,TeacherKey.revoked.is_(False),TeacherKey.expires>stamp,TeacherKey.uses<TeacherKey.limit))
        if not invite:raise HTTPException(403,'Invalid, expired, revoked or exhausted faculty invite.')
    if not email_ready:
        # Signup without mail must still persist through the configured SQLAlchemy database.
        # Faculty invite requirements continue to apply, and invites are consumed atomically.
        pending=db.get(EmailVerification,data.email)
        if pending is not None:db.delete(pending)
        if data.role=='teacher' and teacher_key_digest:
            invite=db.execute(update(TeacherKey).where(TeacherKey.digest==teacher_key_digest,TeacherKey.revoked.is_(False),TeacherKey.expires>stamp,TeacherKey.uses<TeacherKey.limit).values(uses=TeacherKey.uses+1))
            if invite.rowcount!=1:
                db.rollback();raise HTTPException(403,'The faculty invitation expired or was already used. Ask your administrator for a new code.')
        user=User(name=data.name,email=data.email,university_id=data.university_id,password=hasher.hash(data.password),role=data.role,profile=data.model_dump(include={'department','program','semester','campus','designation'}))
        db.add(user)
        try:db.commit()
        except IntegrityError:
            db.rollback();raise HTTPException(409,'Email or university ID is already registered.')
        response.status_code=201
        return {'user':public(user),'message':'Account created and saved. Sign in with your email and password.'}
    code=new_verification_code()
    pending=db.get(EmailVerification,data.email)
    if pending is None:pending=EmailVerification(email=data.email)
    pending.university_id=data.university_id;pending.name=data.name;pending.password=hasher.hash(data.password);pending.role=data.role
    pending.profile=data.model_dump(include={'department','program','semester','campus','designation'})
    pending.teacher_key_digest=teacher_key_digest;pending.code_digest=verification_digest(data.email,code)
    pending.attempts=0;pending.expires=stamp+timedelta(minutes=15)
    db.add(pending)
    try:
        db.flush()
        send_email(data.email,'Verify your CampusPath account',f'Your CampusPath verification code is {code}. It expires in 15 minutes. Enter it on the verification page to finish creating your account.')
        db.commit()
    except IntegrityError:
        db.rollback();raise HTTPException(409,'Email or university ID is already registered or awaiting verification.')
    except HTTPException:
        db.rollback();raise
    return {'email':data.email,'message':'A verification code was sent to your email address.'}

@router.post('/register/verify')
def verify_registration(data:VerifyRegistration,request:Request,db=Depends(get_db)):
    throttle(db,'verification-check-ip:'+request.client.host,30)
    throttle(db,'verification-check:'+data.email,8)
    pending=db.scalar(select(EmailVerification).where(EmailVerification.email==data.email))
    stamp=now()
    if not pending or pending.expires<=stamp or pending.attempts>=5:
        raise HTTPException(400,'Invalid or expired verification code. Request a new code and try again.')
    candidate=verification_digest(data.email,data.code)
    if not secrets.compare_digest(pending.code_digest,candidate):
        changed=db.execute(update(EmailVerification).where(EmailVerification.email==data.email,EmailVerification.code_digest==pending.code_digest,EmailVerification.attempts<5,EmailVerification.expires>stamp).values(attempts=EmailVerification.attempts+1))
        db.commit()
        if changed.rowcount!=1:raise HTTPException(400,'Invalid or expired verification code. Request a new code and try again.')
        raise HTTPException(400,'Invalid or expired verification code. Request a new code and try again.')
    claimed=db.execute(delete(EmailVerification).where(EmailVerification.email==data.email,EmailVerification.code_digest==candidate,EmailVerification.attempts<5,EmailVerification.expires>stamp))
    if claimed.rowcount!=1:
        db.rollback();raise HTTPException(400,'Invalid or expired verification code. Request a new code and try again.')
    if pending.role=='teacher' and (pending.teacher_key_digest or not teacher_self_registration_enabled()):
        invite=db.execute(update(TeacherKey).where(TeacherKey.digest==(pending.teacher_key_digest or ''),TeacherKey.revoked.is_(False),TeacherKey.expires>stamp,TeacherKey.uses<TeacherKey.limit).values(uses=TeacherKey.uses+1))
        if invite.rowcount!=1:
            db.rollback();raise HTTPException(403,'The faculty invitation expired or was already used. Ask your administrator for a new code.')
    user=User(name=pending.name,email=pending.email,university_id=pending.university_id,password=pending.password,role=pending.role,profile=dict(pending.profile or {}))
    db.add(user)
    try:db.commit()
    except IntegrityError:
        db.rollback();raise HTTPException(409,'Email or university ID is already registered.')
    return {'user':public(user),'message':'Email verified. Your account is ready; you can sign in.'}

@router.post('/register/resend')
def resend_registration(data:EmailInput,request:Request,db=Depends(get_db)):
    throttle(db,'verification-resend-ip:'+request.client.host,15)
    throttle(db,'verification-resend:'+data.email,3)
    if not registration_email_ready():raise HTTPException(503,'Email verification is not configured. Ask the administrator to set up SMTP.')
    pending=db.get(EmailVerification,data.email)
    if pending:
        code=new_verification_code();pending.code_digest=verification_digest(data.email,code);pending.attempts=0;pending.expires=now()+timedelta(minutes=15)
        try:
            send_email(data.email,'Your CampusPath verification code',f'Your new CampusPath verification code is {code}. It expires in 15 minutes. Enter it on the verification page to finish creating your account.')
            db.commit()
        except HTTPException:db.rollback();raise
    return {'message':'If a signup is waiting for verification, a new code has been sent.'}
@router.post('/login')
def login(data:Login,request:Request,response:Response,db=Depends(get_db)):
    throttle(db,'login-ip:'+request.client.host,60)
    throttle(db,'login-user:'+data.email.lower(),8)
    user=db.scalar(select(User).where(User.email==data.email.lower()))
    valid=check_password(user.password if user else DUMMY,data.password)
    if not user or not user.active or not valid: raise HTTPException(401,'Invalid email or password.')
    db.execute(delete(LoginThrottle).where(LoginThrottle.key==digest('login-user:'+data.email.lower())))
    old=request.cookies.get('campus_session')
    if old: db.execute(delete(Session).where(Session.digest==digest(old)))
    token,csrf=secrets.token_urlsafe(32),secrets.token_urlsafe(32)
    db.add(Session(digest=digest(token),user_id=user.id,csrf=csrf,expires=now()+timedelta(hours=SESSION_HOURS)))
    audit(db,user,'login','session')
    db.commit()
    response.set_cookie('campus_session',token,httponly=True,secure=COOKIE_SECURE,samesite='strict',max_age=SESSION_HOURS*3600,path='/')
    return {'user':public(user),'csrf':csrf}
@router.get('/me')
def me(request:Request,user=Depends(current_user)):
    return {'user':public(user),'csrf':request.state.session.csrf}
@router.post('/logout')
def logout(request:Request,response:Response,user=Depends(current_user),db=Depends(get_db)):
    db.execute(delete(Session).where(Session.digest==request.state.session.digest));db.commit()
    response.delete_cookie('campus_session',path='/')
    return {'ok':True}
@router.post('/forgot')
def forgot(data:EmailInput,request:Request,db=Depends(get_db)):
    throttle(db,'reset:'+request.client.host,8)
    if not email_delivery_ready(): raise HTTPException(503,'Password recovery email is not configured. Ask the administrator.')
    user=db.scalar(select(User).where(User.email==data.email.lower()))
    if user:
        token=secrets.token_urlsafe(32)
        db.execute(delete(ResetToken).where(ResetToken.user_id==user.id))
        db.add(ResetToken(digest=digest(token),user_id=user.id,expires=now()+timedelta(minutes=30)))
        try:
            send_email(user.email,'CampusPath password reset','Your one-time reset token (valid for 30 minutes):\n'+token+'\nOpen CampusPath > Forgot password > Reset with token.')
            db.commit()
        except HTTPException:
            db.rollback()
            raise
    return {'message':'If that account exists, a recovery message has been sent.'}
@router.post('/reset')
def reset(data:ResetInput,request:Request,db=Depends(get_db)):
    throttle(db,'reset-use:'+request.client.host,10)
    token=db.get(ResetToken,digest(data.token))
    if not token or token.expires<now(): raise HTTPException(400,'Invalid or expired token.')
    uid=token.user_id
    claimed=db.execute(delete(ResetToken).where(ResetToken.digest==digest(data.token),ResetToken.expires>now()))
    if claimed.rowcount!=1:
        db.rollback()
        raise HTTPException(400,'Invalid or already-used token.')
    db.get(User,uid).password=hasher.hash(data.password)
    db.execute(delete(ResetToken).where(ResetToken.user_id==uid))
    db.execute(delete(Session).where(Session.user_id==uid));db.commit()
    return {'message':'Password reset. Sign in with your new password.'}
