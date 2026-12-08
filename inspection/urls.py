from django.urls import path

from . import views

urlpatterns = [
    path('', views.home, name='inspection_home'),
    path('new/', views.create, name='inspection_create'),
    path('<int:pk>/', views.edit, name='inspection_edit'),
    path('<int:pk>/save/', views.save, name='inspection_save'),
    path('<int:pk>/delete/', views.delete, name='inspection_delete'),
    path('<int:pk>/preview/', views.preview, name='inspection_preview'),
    path('<int:pk>/view/', views.view, name='inspection_view'),
    path('<int:pk>/download/', views.download, name='inspection_download'),
    path('api/devices/', views.api_devices, name='inspection_api_devices'),
    path('stats/', views.stats, name='inspection_stats'),
    path('reports/', views.report_list, name='inspection_reports'),
    path('signature/', views.signature_get, name='inspection_signature'),
    path('signature/preview/', views.signature_preview, name='inspection_signature_preview'),
    path('signature/save/', views.signature_save, name='inspection_signature_save'),
    path('signature/delete/', views.signature_delete, name='inspection_signature_delete'),
    path('signed/search/', views.signed_search, name='inspection_signed_search'),
    path('<int:pk>/signed/', views.signed_upload, name='inspection_signed_upload'),
    path('<int:pk>/signed/file/', views.signed_file, name='inspection_signed_file'),
    path('<int:pk>/signed/delete/', views.signed_delete, name='inspection_signed_delete'),
    path('<int:pk>/periods/', views.periods, name='inspection_periods'),
    path('<int:pk>/complete/', views.complete, name='inspection_complete'),
    path('presets/save/', views.preset_save, name='inspection_preset_save'),
    path('presets/<int:pk>/', views.preset_load, name='inspection_preset_load'),
    path('presets/<int:pk>/delete/', views.preset_delete, name='inspection_preset_delete'),
    path('checks/register/', views.check_register, name='inspection_check_register'),
    path('checks/<int:pk>/update/', views.check_update, name='inspection_check_update'),
    path('checks/<int:pk>/delete/', views.check_delete, name='inspection_check_delete'),
]
