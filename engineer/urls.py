from django.urls import path

from . import views

urlpatterns = [
    path('', views.home, name='engineer_home'),
    path('api/board/', views.api_board, name='engineer_api_board'),
    path('api/summary/', views.api_summary, name='engineer_api_summary'),
    path('api/history/', views.api_history, name='engineer_api_history'),
    path('api/rule/', views.api_rule, name='engineer_api_rule'),
    path('export/', views.export_xlsx, name='engineer_export'),
    path('api/plan/', views.api_plan, name='engineer_api_plan'),
    path('api/apply/', views.api_apply, name='engineer_api_apply'),
    path('api/undo/<int:pk>/', views.api_undo, name='engineer_api_undo'),
]
