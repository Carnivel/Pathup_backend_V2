from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core_v2", "0007_application_compatibility")]
    operations = [
        migrations.AddField("campus", "maps_url", models.URLField(max_length=2048, null=True, blank=True)),
        migrations.AddField("campus", "youtube_url", models.URLField(max_length=2048, null=True, blank=True)),
        migrations.AddField("campus", "campus_image", models.CharField(max_length=1024, null=True, blank=True)),
    ]
