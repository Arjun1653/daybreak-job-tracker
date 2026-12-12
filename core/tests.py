from django.test import TestCase

from .admin import EvidenceReviewForm
from .models import EvidenceItem, Profile


class ReviewTest(TestCase):
    def test_only_exact_reviewed_claim_is_available(self):
        profile = Profile.objects.create(full_name="Example")
        data = dict(profile=profile.pk, category="project", subject="Demo",
                    claim="Built a dashboard.", source_reference="Résumé p. 1")
        draft = EvidenceReviewForm(data=data)
        self.assertTrue(draft.is_valid(), draft.errors)
        item = draft.save()
        self.assertEqual(EvidenceItem.confirmed_for(profile), [])
        review = EvidenceReviewForm(data={**data, "confirm": True}, instance=item)
        self.assertTrue(review.is_valid(), review.errors)
        review.save()
        self.assertEqual(EvidenceItem.confirmed_for(profile), [item])
        EvidenceItem.objects.filter(pk=item.pk).update(claim="Led a dashboard team.")
        self.assertEqual(EvidenceItem.confirmed_for(profile), [])
