from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import ExternalViewSet, MnThesaurusViewSet

router = DefaultRouter()
router.register(r'external', ExternalViewSet, basename='external')
router.register(r'mn-thesaurus', MnThesaurusViewSet, basename='mn-thesaurus')

urlpatterns = [
    path('', include(router.urls)),
]