from django.contrib import admin

from .models import Video, TranscriptSegment, Part, Question

# Register your models here.
admin.site.register(Video)
admin.site.register(TranscriptSegment)
admin.site.register(Part)
admin.site.register(Question)
