from django.contrib.auth import login, logout
from django.db.models import ProtectedError
from rest_framework import generics, status, viewsets
from rest_framework.decorators import action, api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from django.db.models import IntegerField, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce

from .models import (
    AccountType,
    ParentProfile,
    PositionAssignment,
    StaffProfile,
    StudentProfile,
    User,
)
from .passwords import DEFAULT_PASSWORD
from .permissions import IsAdminAccount, IsAdminOrPrincipal, can_manage_accounts, user_positions
from .throttles import LoginRateThrottle
from .serializers import (
    LoginSerializer,
    ParentProfileSerializer,
    PositionAssignmentSerializer,
    StaffProfileSerializer,
    StudentProfileSerializer,
    UserSerializer,
)


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([LoginRateThrottle])
def login_view(request):
    serializer = LoginSerializer(data=request.data, context={"request": request})
    serializer.is_valid(raise_exception=True)
    user = serializer.validated_data["user"]
    login(request, user)
    return Response({"user": UserSerializer(user).data})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def logout_view(request):
    logout(request)
    return Response({"detail": "Logged out."})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def change_password_view(request):
    if request.user.account_type == AccountType.STUDENT:
        return Response(
            {"detail": "Students cannot change their password. Ask the school office."},
            status=status.HTTP_403_FORBIDDEN,
        )
    current = request.data.get("current_password") or request.data.get("old_password")
    new_password = request.data.get("new_password") or request.data.get("password")
    if not current or not new_password:
        return Response(
            {"detail": "current_password and new_password are required."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if len(str(new_password)) < 8:
        return Response(
            {"detail": "new_password must be at least 8 characters."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    user = request.user
    if not user.check_password(current):
        return Response(
            {"detail": "Current password is incorrect."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    user.set_password(new_password)
    user.must_change_password = False
    user.save(update_fields=["password", "must_change_password"])
    login(request, user)
    return Response({"detail": "Password updated.", "must_change_password": False})


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def me_view(request):
    user = request.user
    data = UserSerializer(user).data
    data["positions"] = PositionAssignmentSerializer(user_positions(user), many=True).data
    if hasattr(user, "staff_profile"):
        data["staff_profile_id"] = user.staff_profile.id
    if hasattr(user, "student_profile"):
        data["student_profile_id"] = user.student_profile.id
        data["student_code"] = user.student_profile.student_id
    if hasattr(user, "parent_profile"):
        data["parent_profile_id"] = user.parent_profile.id
        data["children"] = list(
            user.parent_profile.children.values("id", "student_id", "full_name")
        )
    return Response(data)


@api_view(["GET"])
@permission_classes([AllowAny])
def csrf_view(request):
    from django.middleware.csrf import get_token

    return Response({"csrfToken": get_token(request)})


class StaffViewSet(viewsets.ModelViewSet):
    queryset = (
        StaffProfile.objects.select_related("user")
        .prefetch_related("positions")
        .order_by("full_name")
    )
    serializer_class = StaffProfileSerializer
    permission_classes = [IsAdminAccount]
    search_fields = ["full_name", "user__username", "user__email", "phone_number"]

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        staff = serializer.save()
        headers = self.get_success_headers(serializer.data)
        payload = serializer.data
        payload["username"] = staff.user.username
        payload["temporary_password"] = getattr(staff, "_temp_password", None)
        return Response(payload, status=status.HTTP_201_CREATED, headers=headers)

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop("partial", False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        staff = serializer.save()
        payload = serializer.data
        payload["username"] = staff.user.username
        if getattr(staff, "_temp_password", None):
            payload["temporary_password"] = staff._temp_password
        return Response(payload)

    def partial_update(self, request, *args, **kwargs):
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        staff = self.get_object()
        user = staff.user
        if user.pk == request.user.pk:
            return Response(
                {"detail": "You cannot delete the account you are signed in with."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if (user.username or "").lower() == "admin" or user.is_superuser:
            return Response(
                {"detail": "The primary admin account cannot be deleted."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if user.account_type == AccountType.ADMIN:
            others = (
                User.objects.filter(account_type=AccountType.ADMIN, is_active=True)
                .exclude(pk=user.pk)
                .exists()
            )
            if not others:
                return Response(
                    {"detail": "Keep at least one active admin account."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        try:
            # Scores, fees, and attendance keep their rows; the login link is cleared.
            user.delete()
        except ProtectedError:
            return Response(
                {
                    "detail": "This account is still linked to records that cannot be removed. Deactivate it instead.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"], url_path="reset-password")
    def reset_password(self, request, pk=None):
        staff = self.get_object()
        staff.user.set_password(DEFAULT_PASSWORD)
        staff.user.must_change_password = False
        staff.user.save(update_fields=["password", "must_change_password"])
        return Response(
            {
                "detail": f"Password reset to {DEFAULT_PASSWORD}.",
                "username": staff.user.username,
            }
        )


class StudentViewSet(viewsets.ModelViewSet):
    queryset = StudentProfile.objects.select_related(
        "user", "class_arm", "class_arm__class_level"
    ).all()
    serializer_class = StudentProfileSerializer
    permission_classes = [IsAuthenticated]
    search_fields = ["full_name", "student_id", "guardian_name", "guardian_email"]
    filterset_fields = ["class_arm", "admission_year", "is_active"]

    def get_permissions(self):
        if self.action in ("create", "update", "partial_update", "destroy"):
            return [IsAdminOrPrincipal()]
        return [IsAuthenticated()]

    def get_queryset(self):
        from academics.models import Term
        from assessments.models import StudentFormRecord

        user = self.request.user
        qs = super().get_queryset()
        class_level = self.request.query_params.get("class_level")
        if class_level:
            qs = qs.filter(class_arm__class_level_id=class_level)

        active_term_id = (
            Term.objects.filter(is_active=True).order_by("-id").values("id")[:1]
        )
        session_subquery = StudentFormRecord.objects.filter(
            student_id=OuterRef("pk"),
            term_id=Subquery(active_term_id),
        ).values("days_present")[:1]
        qs = qs.annotate(
            annotated_total_attendance=Coalesce(
                Sum("form_records__days_present"),
                Value(0),
                output_field=IntegerField(),
            ),
            annotated_session_attendance=Coalesce(
                Subquery(session_subquery, output_field=IntegerField()),
                Value(0),
                output_field=IntegerField(),
            ),
        ).order_by(
            "class_arm__class_level__order",
            "class_arm__name",
            "full_name",
            "student_id",
        )

        if can_manage_accounts(user) or user.account_type in ("principal", "accountant"):
            return qs
        from accounts.permissions import can_view_all_results, teacher_visible_class_arm_ids

        if can_view_all_results(user):
            return qs
        if user.account_type == "student" and hasattr(user, "student_profile"):
            return qs.filter(id=user.student_profile.id)
        if user.account_type == "parent" and hasattr(user, "parent_profile"):
            return qs.filter(parents=user.parent_profile)
        arms = teacher_visible_class_arm_ids(user)
        if arms:
            return qs.filter(class_arm_id__in=arms)
        return qs.none()

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        student = serializer.save()
        fee_warning = None
        try:
            from fees.views import ensure_bill_for_student

            ensure_bill_for_student(student, updated_by=request.user)
        except Exception as exc:  # noqa: BLE001
            fee_warning = str(exc) or "Fee bill could not be created."
        payload = serializer.data
        payload["temporary_password"] = getattr(student, "_temp_password", None)
        if fee_warning:
            payload["fee_warning"] = fee_warning
        return Response(payload, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop("partial", False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        student = serializer.save()
        payload = serializer.data
        if getattr(student, "_temp_password", None):
            payload["temporary_password"] = student._temp_password
        return Response(payload)

    def partial_update(self, request, *args, **kwargs):
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)


class ParentViewSet(viewsets.ModelViewSet):
    queryset = ParentProfile.objects.select_related("user").prefetch_related("children").all()
    serializer_class = ParentProfileSerializer
    permission_classes = [IsAdminAccount]
    search_fields = ["full_name", "user__email", "phone_number"]

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        parent = serializer.save()
        payload = serializer.data
        payload["username"] = parent.user.username
        payload["temporary_password"] = getattr(parent, "_temp_password", None)
        return Response(payload, status=status.HTTP_201_CREATED)


class PositionAssignmentViewSet(viewsets.ModelViewSet):
    queryset = PositionAssignment.objects.select_related("staff", "department", "class_arm").all()
    serializer_class = PositionAssignmentSerializer
    permission_classes = [IsAdminAccount]
    filterset_fields = ["staff", "position", "is_active"]
