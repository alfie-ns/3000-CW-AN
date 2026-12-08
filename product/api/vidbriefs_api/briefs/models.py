from django.conf import settings
from django.db import models

# Create your models here.

"""Video model representing a YouTube video."""
class Video(models.Model):
    youtube_id = models.CharField(max_length=11, unique=True)  # YouTube ids are natively 11 characters long
    title = models.CharField(max_length=255)
    duration = models.FloatField(null=True, blank=True)  # seconds; empty when yt-dlp could not say
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.title

"""Videos and its associated data."""
class TranscriptSegment(models.Model):
    video = models.ForeignKey(Video, on_delete=models.CASCADE, related_name='segments')
    start = models.FloatField()  # seconds into the video
    end = models.FloatField()
    text = models.TextField()

    class Meta:
        ordering = ['video', 'start']

    def __str__(self):
        return f'{self.video} @ {self.start:.1f}s'

"""Parts of a video, typically derived from its transcript."""
class Part(models.Model):
    video = models.ForeignKey(Video, on_delete=models.CASCADE, related_name='parts')
    start = models.FloatField()  # seconds into the video
    end = models.FloatField()
    text = models.TextField()

    class Meta:
        ordering = ['video', 'start']

    def __str__(self):
        return f'{self.video} part @ {self.start:.1f}s'

"""Questions asked by users about videos."""
class Question(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='questions')
    video = models.ForeignKey(Video, on_delete=models.CASCADE, related_name='questions') # 
    text = models.TextField()
    asked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['asked_at']

    def __str__(self):
        return self.text[:50]
