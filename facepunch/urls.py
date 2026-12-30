from django.urls import path

from facepunch.views import archive_asset
from facepunch.views import archive_data
from facepunch.views import archive_detail
from facepunch.views import archive_html
from facepunch.views import archive_list

app_name = "facepunch"

urlpatterns = [
    path("", archive_list, name="list"),
    path("<int:pk>/", archive_detail, name="detail"),
    path("<int:pk>/html/", archive_html, name="html"),
    path("<int:pk>/data/", archive_data, name="data"),
    path("<int:pk>/files/<int:asset_id>/", archive_asset, name="asset"),
]
