from django.urls import path

from .views import AcademicInsightsView, ReportGeneratorView, SchoolAssistantView

urlpatterns = [
    path('assistant/ask/', SchoolAssistantView.as_view(), name='ai-assistant-ask'),
    path('insights/academic/', AcademicInsightsView.as_view(), name='ai-academic-insights'),
    path('reports/generate/', ReportGeneratorView.as_view(), name='ai-report-generate'),
]
