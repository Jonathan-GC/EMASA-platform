from rest_framework import viewsets
from rest_framework.response import Response
from django.contrib.auth.models import Group

from .models import Workspace, Tenant, Subscription
from roles.models import WorkspaceMembership
from .serializers import WorkspaceSerializer, TenantSerializer, SubscriptionSerializer

from roles.permissions import HasContextualPermission, HasPermission
from guardian.shortcuts import get_objects_for_user

from chirpstack.chirpstack_api import (
    sync_tenant_get,
    sync_tenant_create,
    sync_tenant_destroy,
    sync_tenant_update,
)

from loguru import logger
from drf_spectacular.utils import extend_schema_view, extend_schema

from roles.helpers import (
    assign_new_tenant_base_permissions,
    assign_new_workspace_base_permissions,
    assign_created_instance_permissions,
)

from rest_framework.decorators import action
from rest_framework.permissions import IsAdminUser, IsAuthenticated

from .helpers import (
    get_or_create_default_workspace,
    get_no_role,
    get_or_create_admin_role,
    get_global_tenant,
)
from platform_backend.audit_mixins import AuditActionMixin


@extend_schema_view(
    list=extend_schema(description="Workspace List"),
    create=extend_schema(description="Workspace Create"),
    retrieve=extend_schema(description="Workspace Retrieve"),
    update=extend_schema(description="Workspace Update"),
    partial_update=extend_schema(description="Workspace Partial Update"),
    destroy=extend_schema(description="Workspace Destroy"),
)
class WorkspaceViewSet(AuditActionMixin, viewsets.ModelViewSet):
    queryset = Workspace.objects.all()
    serializer_class = WorkspaceSerializer
    permission_classes = [HasContextualPermission]
    scope = "workspace"

    def get_queryset(self):
        user = self.request.user
        active_tenant = getattr(self.request, "tenant", getattr(user, "tenant", None))
        is_global_user = user.is_superuser or bool(
            getattr(user, "tenant", None) and user.tenant.is_global
        )
        has_explicit_header = bool(
            (hasattr(self.request, "headers") and self.request.headers.get("X-Tenant-ID"))
            or (hasattr(self.request, "META") and self.request.META.get("HTTP_X_TENANT_ID"))
        )

        # Resolve hall-pass workspace IDs once (empty for superusers).
        if not user.is_superuser:
            from support.queryset import get_pass_workspace_ids
            pass_ws_ids = get_pass_workspace_ids(user)
        else:
            pass_ws_ids = []

        if user.is_superuser:
            qs = Workspace.objects.all()
        else:
            qs = get_objects_for_user(
                user,
                "organizations.view_workspace",
                klass=Workspace,
                accept_global_perms=False,
            )
            # Hall passes do not create Guardian rows; union pass-covered
            # workspaces so they appear in the listing.
            if pass_ws_ids:
                qs = (qs | Workspace.objects.filter(id__in=pass_ws_ids)).distinct()

        if has_explicit_header and active_tenant:
            qs = qs.filter(tenant=active_tenant)
        elif not is_global_user:
            if active_tenant:
                # Preserve pass-covered workspaces even when they belong
                # to a different tenant than the user's own.
                if pass_ws_ids:
                    from django.db.models import Q
                    qs = qs.filter(Q(tenant=active_tenant) | Q(id__in=pass_ws_ids))
                else:
                    qs = qs.filter(tenant=active_tenant)
            else:
                # No tenant context — return only pass-covered workspaces
                # if any, otherwise nothing.
                if not pass_ws_ids:
                    qs = Workspace.objects.none()

        return qs

    def perform_create(self, serializer):
        user = self.request.user
        active_tenant = getattr(self.request, "tenant", getattr(user, "tenant", None))
        global_tenant = get_global_tenant()

        workspace_tenant = serializer.validated_data.get("tenant")

        is_global_user = user.is_superuser or bool(
            getattr(user, "tenant", None)
            and (user.tenant.is_global or (global_tenant and user.tenant == global_tenant))
        )

        if not is_global_user and (active_tenant is None or workspace_tenant != active_tenant):
            logger.warning(
                f"Active tenant {active_tenant} does not match workspace tenant {workspace_tenant}"
            )
            raise PermissionError(
                "User does not have permission to create workspace for this tenant"
            )

        instance = serializer.save()

        admin_role = get_or_create_admin_role(instance)
        if not user.is_superuser:
            workspace_membership, created = WorkspaceMembership.objects.get_or_create(
                workspace=instance, user=user, role=admin_role
            )
            if created:
                logger.debug(
                    f"Created workspace membership for user {user.username} in workspace {instance.name}"
                )
        get_no_role(instance)
        assign_new_workspace_base_permissions(instance, user)
        logger.debug(
            f"Assigned base workspace permissions to user {user.username} for workspace {instance.name}"
        )


@extend_schema_view(
    list=extend_schema(description="Tenant List"),
    create=extend_schema(description="Tenant Create"),
    retrieve=extend_schema(description="Tenant Retrieve"),
    update=extend_schema(description="Tenant Update"),
    partial_update=extend_schema(description="Tenant Partial Update"),
    destroy=extend_schema(description="Tenant Destroy"),
    get_tenant_by_cs_id=extend_schema(description="Get Tenant by CS ID"),
)
class TenantViewSet(AuditActionMixin, viewsets.ModelViewSet):
    queryset = Tenant.objects.all()
    serializer_class = TenantSerializer
    permission_classes = [HasContextualPermission]
    scope = "tenant"

    def get_queryset(self):
        user = self.request.user
        active_tenant = getattr(self.request, "tenant", getattr(user, "tenant", None))
        has_explicit_header = bool(
            (hasattr(self.request, "headers") and self.request.headers.get("X-Tenant-ID"))
            or (hasattr(self.request, "META") and self.request.META.get("HTTP_X_TENANT_ID"))
        )

        if user.is_superuser:
            if has_explicit_header and active_tenant:
                return Tenant.objects.filter(id=active_tenant.id)
            return Tenant.objects.all()

        if getattr(user, "tenant", None) and user.tenant.is_global:
            if has_explicit_header and active_tenant:
                return Tenant.objects.filter(id=active_tenant.id)
            return get_objects_for_user(
                user,
                "organizations.view_tenant",
                klass=Tenant,
                accept_global_perms=False,
            )

        if active_tenant:
            return Tenant.objects.filter(id=active_tenant.id)

        return Tenant.objects.none()

    def perform_create(self, serializer):
        user = self.request.user
        logger.debug(f"Creating tenant by user {user.username}")

        instance = serializer.save()

        if not user.is_superuser and not user.tenant:
            logger.debug(f"Assigning tenant {instance.name} to user {user.username}")
            user.tenant = instance
            logger.debug(
                f"Assigned tenant {instance.name} to user {user.username}: {user.tenant}"
            )
            workspace = get_or_create_default_workspace(instance)
            admin_role = get_or_create_admin_role(workspace)
            workspace_membership, created = WorkspaceMembership.objects.get_or_create(
                workspace=workspace, user=user, role=admin_role
            )
            if created:
                logger.debug(
                    f"Created workspace membership for user {user.username} in workspace {workspace.name} with role {admin_role.name}"
                )
            elif not workspace_membership:
                logger.debug(
                    f"Coudn't find workspace membership for user {user.username} in workspace {workspace.name}, creating new one"
                )
            get_no_role(workspace)
            user.save()

        else:
            logger.debug(
                f"User {user.username} is superuser, not assigning tenant automatically"
            )
            # Creating workspace and admin role defaults anyways
            workspace = get_or_create_default_workspace(instance)
            get_or_create_admin_role(workspace)
            get_no_role(workspace)  # Ensure "No Role" exists

        assign_new_tenant_base_permissions(instance, user)

        sync_response = sync_tenant_create(instance)

        if sync_response is None:
            logger.error(
                f"No se han realizado cambios en Chirpstack, verifique en los logs"
            )
            return

        if sync_response.status_code != 200:
            logger.error(
                f"Error al sincronizar el tenant {instance.name} con Chirpstack: {sync_response.status_code}"
            )
        else:
            logger.debug(f"Se ha sincronizado el tenant {instance.name} con Chirpstack")

    def perform_update(self, serializer):
        instance = serializer.save()

        sync_response = sync_tenant_update(instance)

        if sync_response is None:
            logger.error(
                f"No se han realizado cambios en Chirpstack, verifique en los logs"
            )
            return

        if sync_response.status_code != 200:
            logger.error(
                f"Error al sincronizar el tenant {instance.name} con Chirpstack: {sync_response.status_code}"
            )
        else:
            logger.debug(f"Se ha sincronizado el tenant {instance.name} con Chirpstack")

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()

        sync_tenant_get(instance)
        instance.refresh_from_db()
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())

        for tenant in queryset:
            sync_response = sync_tenant_get(tenant)
            if sync_response is None:
                logger.error(
                    f"No se han realizado cambios en Chirpstack, verifique en los logs"
                )
                continue

            if sync_response.status_code != 200:
                logger.error(
                    f"Error al sincronizar el tenant {tenant.name} con Chirpstack: {sync_response.status_code}"
                )
            else:
                logger.debug(
                    f"Se ha sincronizado el tenant {tenant.name} con Chirpstack"
                )
            tenant.refresh_from_db()

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    def perform_destroy(self, instance):
        sync_response = sync_tenant_destroy(instance)

        if sync_response is None:
            logger.error(
                f"No se han realizado cambios en Chirpstack, verifique en los logs"
            )
            return

        if sync_response.status_code != 200:
            logger.error(
                f"Error al sincronizar el tenant {instance.name} con Chirpstack: {sync_response.status_code}"
            )
        else:
            logger.debug(f"Se ha sincronizado el tenant {instance.name} con Chirpstack")

        instance.delete()

    @action(
        detail=False,
        methods=["get"],
        url_path="by-cs-id/(?P<cs_tenant_id>[^/.]+)",
        permission_classes=[HasPermission],
        scope="tenant",
    )
    def get_tenant_by_cs_id(self, request, cs_tenant_id=None):
        """
        Custom action to get tenant details by CS tenant ID.
        """
        try:
            tenant = Tenant.objects.filter(cs_tenant_id=cs_tenant_id).first()
            serializer = self.get_serializer(tenant)
            return Response(serializer.data)
        except Tenant.DoesNotExist:
            return Response({"detail": "Tenant not found."}, status=404)

    @action(
        detail=True,
        methods=["get"],
        permission_classes=[HasPermission],
        scope="tenant",
    )
    def workspaces(self, request, pk=None):
        """
        Custom action to get all workspaces associated with a tenant.
        """
        try:
            tenant = self.get_object()
            workspaces = Workspace.objects.filter(tenant=tenant)
            serializer = WorkspaceSerializer(workspaces, many=True)
            return Response(serializer.data)
        except Tenant.DoesNotExist:
            return Response({"detail": "Tenant not found."}, status=404)


@extend_schema_view(
    list=extend_schema(description="Subscription List"),
    create=extend_schema(description="Subscription Create"),
    retrieve=extend_schema(description="Subscription Retrieve"),
    update=extend_schema(description="Subscription Update"),
    partial_update=extend_schema(description="Subscription Partial Update"),
    destroy=extend_schema(description="Subscription Destroy"),
)
class SubscriptionViewSet(AuditActionMixin, viewsets.ModelViewSet):
    queryset = Subscription.objects.all()
    serializer_class = SubscriptionSerializer
    permission_classes = [IsAuthenticated]
    scope = "subscription"

    def get_queryset(self):
        return Subscription.objects.all()

    def get_permissions(self):
        if self.action in ["create", "update", "partial_update", "destroy"]:
            return [IsAdminUser()]
        return [IsAuthenticated()]

    def perform_create(self, serializer):
        instance = serializer.save()
        assign_created_instance_permissions(instance, self.request.user)
