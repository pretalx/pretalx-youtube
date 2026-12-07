import copy

from django import forms
from django.utils.translation import gettext_lazy as _

from pretalx.common.forms.renderers import InlineFormRenderer
from pretalx.common.forms.widgets import ClearableBasenameFileInput

from .models import YouTubeLink
from .utils import extract_video_id


class FileUploadForm(forms.Form):
    default_renderer = InlineFormRenderer

    file = forms.FileField(label=_("File"), widget=ClearableBasenameFileInput)


class YouTubeUrlForm(forms.Form):
    def __init__(self, *args, event, **kwargs):
        super().__init__(*args, **kwargs)

        if not event or not event.current_schedule:
            return

        self.talks = (
            event.current_schedule.talks.all()
            .filter(is_visible=True, submission__isnull=False)
            .select_related("submission", "submission__event")
            .order_by("start")
        )
        youtube_data = {
            v.submission.code: v.youtube_link
            for v in YouTubeLink.objects.filter(submission__event=event).select_related(
                "submission"
            )
        }
        s = _("Go to video.")
        p = _("Go to talk page.")
        for talk in self.talks:
            link = youtube_data.get(talk.submission.code)
            help_text = f'<a href="{talk.submission.urls.public.full()}" target="_blank">{p}</a>'
            if link:
                help_text += f' | <a href="{link}" target="_blank">{s}</a>'

            self.fields[f"video_id_{talk.submission.code}"] = forms.URLField(
                required=False,
                label=talk.submission.title,
                widget=forms.TextInput(attrs={"placeholder": ""}),
                initial=link,
                help_text=help_text,
            )

    def clean(self):
        result = {}
        for key, value in copy.copy(self.cleaned_data).items():
            if not value:
                result[key] = None
                continue
            video_id = extract_video_id(value)
            if not video_id:
                self.add_error(key, _("Please provide a YouTube URL!"))
            else:
                result[key] = video_id
        return result

    def save(self, user=None):
        existing = {
            link.submission_id: link
            for link in YouTubeLink.objects.filter(
                submission__in=[talk.submission for talk in self.talks]
            )
        }
        for talk in self.talks:
            submission = talk.submission
            video_id = self.cleaned_data.get(f"video_id_{submission.code}")
            link = existing.get(submission.pk)
            if video_id:
                if link and link.video_id == video_id:
                    continue
                YouTubeLink.objects.update_or_create(
                    submission=submission, defaults={"video_id": video_id}
                )
                action = "pretalx_youtube.link.changed"
            elif link:
                link.delete()
                action = "pretalx_youtube.link.deleted"
            else:
                continue
            submission.log_action(action, person=user, orga=True)
