from django.urls import path

from publishers import views

app_name = "publishers"

urlpatterns = [
    path("", views.archive_list, name="list"),
    path("<int:pk>/", views.archive_detail, name="detail"),
    path("<int:pk>/html/", views.archive_source, {"field": "html"}, name="html"),
    path(
        "<int:pk>/source/",
        views.archive_source,
        {"field": "raw_json"},
        name="source",
    ),
    path("<int:pk>/data/", views.archive_source, {"field": "data"}, name="data"),
    path("<int:pk>/files/<int:asset_id>/", views.archive_asset, name="asset"),
]
