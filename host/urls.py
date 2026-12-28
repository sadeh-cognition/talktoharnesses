from django.contrib import admin
from django.contrib.staticfiles.views import serve
from django.urls import include, path, re_path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/v1/", include("talktoharnesses.django.api.urls")),
    # The admin's styles, also with TTH_DEBUG off: no web server serves them.
    re_path(r"^static/(?P<path>.*)$", serve, {"insecure": True}),
]
