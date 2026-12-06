from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import Group
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from .models import Usuario

# Fuera del admin lo que el equipo no usa:
# - Grupos: los permisos se dan por usuario (o superusuario), no por grupo.
# - Tokens de la lista negra de JWT: los maneja simplejwt al rotar el refresh token
#   (BLACKLIST_AFTER_ROTATION); la app y sus tablas siguen instaladas, sólo se ocultan.
admin.site.unregister(Group)
admin.site.unregister(OutstandingToken)
admin.site.unregister(BlacklistedToken)


def _sin_grupos(fieldsets):
    """Quita el campo `groups` de los fieldsets de UserAdmin."""
    return tuple(
        (nombre, {**opciones, "fields": tuple(f for f in opciones["fields"] if f != "groups")})
        for nombre, opciones in fieldsets
    )


class CustomUserAdmin(UserAdmin):

    list_display = ("username", "email", "first_name", "second_name", "is_staff", "is_active")

    fieldsets = _sin_grupos(UserAdmin.fieldsets) + (
        ("Información adicional", {
            "fields": (
                "tipo_usuario",
                "nit",
                "second_name",
                "second_last_name",
                "address",
                "phone",
                "updated_at",
                "deleted_at"
            )
        }),
    )

    add_fieldsets = UserAdmin.add_fieldsets + (
        ("Información adicional", {
            "fields": (
                "tipo_usuario",
                "nit",
                "second_name",
                "second_last_name",
                "address",
                "phone"
            )
        }),
    )


    readonly_fields = ("updated_at", "deleted_at")
    list_filter = ("is_staff", "is_superuser", "is_active")
    filter_horizontal = ("user_permissions",)

    def has_delete_permission(self, request, obj=None):

        if obj is not None:

            if obj.is_superuser:
                return False

        return super().has_delete_permission(request, obj)

admin.site.register(Usuario, CustomUserAdmin)