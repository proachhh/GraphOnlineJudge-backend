"""班级管理授权。入班邀请码和普通成员关系都不能授予教师管理权限。"""
from datetime import datetime, time, timedelta

from django.db import transaction
from django.db.models import Q
from django.utils.timezone import now

from .access import SchoolAPIView
from .models import Class, ClassGrant, ClassMember
from .serializers import CN_TZ, GrantDecisionSerializer, GrantRequestSerializer


def managed_classes(user):
    if user.is_admin_role():
        return Class.objects.all()
    if not user.is_teacher_or_admin():
        return Class.objects.none()
    authorized = ClassGrant.objects.filter(teacher=user, status="approved", expires_at__gt=now())
    return Class.objects.filter(Q(created_by=user) | Q(pk__in=authorized.values("classroom_id")))


def is_owner(user, group):
    return user.is_admin_role() or (user.is_teacher_or_admin() and group.created_by_id == user.id)


def can_manage(user, group):
    return is_owner(user, group) or managed_classes(user).filter(pk=group.pk).exists()


def covers_classes(user, ids):
    return user.is_admin_role() or bool(ids) and managed_classes(user).filter(pk__in=ids).count() == len(ids)


def local_date(value):
    return value.astimezone(CN_TZ).strftime("%Y-%m-%d %H:%M:%S") if value else None


def summary(grant, admin):
    status = grant.status
    if status in ("pending", "approved") and grant.expires_at <= now():
        status = "expired"
    return {
        "id": grant.pk, "class_id": grant.classroom_id, "teacher": grant.teacher.username,
        "name": grant.classroom.name if admin or status == "approved" else "",
        "status": status, "reason": grant.reason, "requested_at": local_date(grant.requested_at),
        "until": local_date(grant.expires_at - timedelta(seconds=1))[:10],
        "reviewer": grant.reviewed_by.username if grant.reviewed_by else "",
        "reviewed_at": local_date(grant.reviewed_at), "review_note": grant.review_note,
        "revoker": grant.revoked_by.username if grant.revoked_by else "",
        "revoked_at": local_date(grant.revoked_at), "revoke_note": grant.revoke_note,
    }


class ClassGrantAPI(SchoolAPIView):
    def get(self, request):
        if not request.user.is_teacher_or_admin():
            return self.error("仅教师和管理员可查看管理申请")
        admin = request.user.is_admin_role()
        grants = ClassGrant.objects.select_related("classroom", "teacher", "reviewed_by", "revoked_by")
        if not admin:
            grants = grants.filter(teacher=request.user)
        return self.success([summary(g, admin) for g in grants.order_by("-requested_at")])

    @transaction.atomic
    def post(self, request):
        user = request.user
        if not user.is_teacher_or_admin() or user.is_admin_role():
            return self.error("仅普通教师需要申请管理权限")
        form = GrantRequestSerializer(data=request.data)
        if not form.is_valid():
            return self.error("请填写班级编号、申请理由及有效期")
        data = form.validated_data
        if not now().astimezone(CN_TZ).date() <= data["until"] < datetime.max.date():
            return self.error("截止日期不能早于今天")
        group = Class.objects.select_for_update().filter(pk=data["class_id"], status="active").first()
        if not group or is_owner(user, group):
            return self.error("无法申请该班级，请核对编号和班级状态")
        if ClassGrant.objects.filter(classroom=group, teacher=user, status__in=("pending", "approved"),
                                     expires_at__gt=now()).exists():
            return self.error("已有待处理申请或有效授权")
        expires = CN_TZ.localize(datetime.combine(data["until"] + timedelta(days=1), time.min))
        grant = ClassGrant.objects.create(classroom=group, teacher=user, reason=data["reason"], expires_at=expires)
        return self.success(summary(grant, False))

    @transaction.atomic
    def put(self, request):
        if not request.user.is_admin_role():
            return self.error("仅管理员或超级管理员可审批、撤销授权")
        form = GrantDecisionSerializer(data=request.data)
        if not form.is_valid():
            return self.error("请检查审批信息")
        data = form.validated_data
        grant = ClassGrant.objects.select_for_update().filter(pk=data["id"]).first()
        if not grant or grant.teacher_id == request.user.id:
            return self.error("无权处理该申请")
        group = Class.objects.select_for_update().get(pk=grant.classroom_id)
        action, note = data["action"], data["note"]
        if action != "approve" and not note:
            return self.error("请填写拒绝或撤销原因")
        if grant.expires_at <= now() or grant.status != ("approved" if action == "revoke" else "pending"):
            return self.error("申请状态已变化或已过期，请刷新")
        if action == "revoke":
            grant.status = "revoked"
            grant.revoked_by, grant.revoked_at, grant.revoke_note = request.user, now(), note
        else:
            if action == "approve":
                teacher = grant.teacher
                if (group.status != "active" or teacher.is_disabled or not teacher.is_teacher_or_admin()
                        or is_owner(teacher, group)):
                    return self.error("班级或教师状态已变化，无法授权")
                if ClassMember.objects.filter(class_field=group, user=teacher, role="student", status="active").exists():
                    return self.error("申请人仍是本班学生，请先处理学生身份")
            grant.status = "approved" if action == "approve" else "rejected"
            grant.reviewed_by, grant.reviewed_at, grant.review_note = request.user, now(), note
        grant.save()
        return self.success(summary(grant, True))
