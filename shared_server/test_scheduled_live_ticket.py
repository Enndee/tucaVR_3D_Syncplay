import unittest
from dataclasses import replace

from audio_timing import MappedPcmPrimingEvidence
from scheduled_live_ticket import (
    LiveStartBinding,
    LiveStartClockPolicy,
    LiveStartClockQualification,
    LiveStartPipelinePolicy,
    LiveStartPipelineQualification,
    LiveStartPhase,
    StateLiveStartTicketLedger,
)
from timestamped_decode_session import DecoderGeneration


class StateLiveStartTicketLedgerTests(unittest.TestCase):
    def setUp(self):
        self.ledger = StateLiveStartTicketLedger(max_lateness_ns=5)
        self.binding = LiveStartBinding(
            clock_domain_id='a' * 32,
            route_epoch=7,
            route_session='opaque-session',
            state_revision=12,
            media_id='media-id',
            media_generation=3,
            stream_index=1,
            roster_generation=4,
            participants=frozenset(('headset-a', 'headset-b')),
        )

    def reserve_and_ack(self):
        ticket = self.ledger.reserve(self.binding)
        for participant in self.binding.participants:
            for kind in ('ready', 'armed', 'muted'):
                self.assertTrue(self.ledger.acknowledge(ticket, kind, participant))
        return ticket

    def schedule(self, *, target=100):
        ticket = self.reserve_and_ack()
        self.assertTrue(self.ledger.schedule(
            ticket, self.qualification(target),
            self.pipeline_qualification(target), 50))
        return ticket

    def qualification(self, target=100, binding=None):
        binding = binding or self.binding
        policy = LiveStartClockPolicy(
            max_sample_age_ns=100,
            max_uncertainty_twice_ns=100,
            max_offset_deviation_twice_ns=100,
            max_total_uncertainty_twice_ns=100,
            max_relative_drift_ppb=0,
            max_pair_skew_ns=0,
            minimum_lead_ns=1,
        )
        participants = sorted(binding.participants)
        return LiveStartClockQualification(
            binding=binding,
            policy=policy,
            server_clock_id=binding.clock_domain_id,
            deadline_ns=target,
            clock_generation=1,
            deadline_windows_ns=tuple((participant, 90, 90)
                                      for participant in participants),
            selected_samples=tuple(
                (participant, clock_id, 10, 0, 0)
                for participant, clock_id in zip(participants, ('a' * 32, 'b' * 32))),
        )

    def pipeline_qualification(self, target=100, binding=None, *,
                               observed=50, samples=1536, max_age=100):
        binding = binding or self.binding
        evidence = MappedPcmPrimingEvidence(
            pipeline_binding=binding,
            decoder_identity=DecoderGeneration(binding.route_epoch, 2),
            start_sample_offset=0,
            start_ns=target,
            observed_ns=observed,
            queued_samples=samples,
            queued_bytes=samples * 24,
            queued_blocks=1,
        )
        return LiveStartPipelineQualification(
            binding=binding,
            policy=LiveStartPipelinePolicy(
                minimum_queued_samples=1536,
                maximum_evidence_age_ns=max_age),
            deadline_ns=target,
            evidence=evidence,
        )

    def test_binding_requires_exact_two_distinct_participants_and_typed_fields(self):
        for binding in (
                replace(self.binding, participants=frozenset(('only-one',))),
                replace(self.binding, participants=frozenset(('a', 'b', 'c'))),
                replace(self.binding, clock_domain_id='invalid-domain'),
                replace(self.binding, route_epoch=True),
                replace(self.binding, state_revision=0),
                replace(self.binding, stream_index=True),
                replace(self.binding, roster_generation=True)):
            with self.subTest(binding=binding), self.assertRaises(ValueError):
                self.ledger.reserve(binding)

    def test_active_ticket_is_not_replaced_without_teardown_ack(self):
        ticket = self.ledger.reserve(self.binding)
        with self.assertRaisesRegex(RuntimeError, 'still owned'):
            self.ledger.reserve(self.binding)
        self.assertTrue(self.ledger.revoke(ticket, 'cancelled'))
        self.assertFalse(self.ledger.acknowledge_teardown(
            replace(ticket, generation=ticket.generation)))
        self.assertTrue(self.ledger.acknowledge_teardown(ticket))
        replacement = self.ledger.reserve(self.binding)
        self.assertGreater(replacement.generation, ticket.generation)

    def test_all_current_participants_must_be_ready_armed_muted_and_primed(self):
        ticket = self.ledger.reserve(self.binding)
        for participant in ('headset-a',):
            for kind in ('ready', 'armed', 'muted'):
                self.ledger.acknowledge(ticket, kind, participant)
        self.assertFalse(self.ledger.schedule(
            ticket, self.qualification(), self.pipeline_qualification(), 50))
        for kind in ('ready', 'armed', 'muted'):
            self.ledger.acknowledge(ticket, kind, 'headset-b')
        self.assertFalse(self.ledger.schedule(
            ticket, self.qualification(), None, 50))
        self.assertFalse(self.ledger.schedule(
            ticket, None, self.pipeline_qualification(), 50))
        self.assertFalse(self.ledger.schedule(
            ticket, self.qualification(50),
            self.pipeline_qualification(50, observed=40), 50))
        self.assertFalse(self.ledger.schedule(
            ticket, self.qualification(),
            self.pipeline_qualification(target=200), 50))
        self.assertFalse(self.ledger.schedule(
            ticket, self.qualification(),
            self.pipeline_qualification(observed=0, max_age=10), 50))
        self.assertTrue(self.ledger.schedule(
            ticket, self.qualification(), self.pipeline_qualification(), 50))
        self.assertEqual(self.ledger.deadline(ticket), 100)
        self.assertIs(self.ledger.phase(ticket), LiveStartPhase.SCHEDULED)

    def test_acknowledgements_are_roster_bound_and_duplicate_safe(self):
        ticket = self.ledger.reserve(self.binding)
        self.assertFalse(self.ledger.acknowledge(ticket, 'ready', 'observer'))
        self.assertFalse(self.ledger.acknowledge(ticket, 'ready', []))
        self.assertFalse(self.ledger.acknowledge(ticket, 'clock', 'headset-a'))
        self.assertTrue(self.ledger.acknowledge(ticket, 'ready', 'headset-a'))
        self.assertTrue(self.ledger.acknowledge(ticket, 'ready', 'headset-a'))
        self.assertIs(self.ledger.phase(ticket), LiveStartPhase.PREPARING)

    def test_pair_skew_uses_window_half_widths_not_client_boot_origins(self):
        policy = LiveStartClockPolicy(
            max_sample_age_ns=1_000_000_000,
            max_uncertainty_twice_ns=20_000_000,
            max_offset_deviation_twice_ns=20_000_000,
            max_total_uncertainty_twice_ns=40_000_000,
            max_relative_drift_ppb=100_000,
            max_pair_skew_ns=20_000_000,
            minimum_lead_ns=1,
        )
        participants = sorted(self.binding.participants)
        # Clients launched 2.5 s apart, with 5.4 ms and 6.3 ms windows -> 5.85 ms skew.
        qualification = LiveStartClockQualification(
            binding=self.binding,
            policy=policy,
            server_clock_id=self.binding.clock_domain_id,
            deadline_ns=10_000_000_000,
            clock_generation=1,
            deadline_windows_ns=(
                (participants[0], 5_000_000_000, 5_005_400_000),
                (participants[1], 7_500_000_000, 7_506_300_000),
            ),
            selected_samples=(
                (participants[0], 'a' * 32, 9_000_000_000, 0, 5_400_000),
                (participants[1], 'b' * 32, 9_000_000_000, 0, 6_300_000),
            ),
        )
        self.assertEqual(len(qualification.deadline_windows_ns), 2)

        with self.assertRaisesRegex(ValueError, 'pair skew policy'):
            LiveStartClockQualification(
                binding=self.binding,
                policy=policy,
                server_clock_id=self.binding.clock_domain_id,
                deadline_ns=10_000_000_000,
                clock_generation=1,
                deadline_windows_ns=(
                    (participants[0], 5_000_000_000, 5_025_000_000),
                    (participants[1], 5_000_000_000, 5_025_000_000),
                ),
                selected_samples=(
                    (participants[0], 'a' * 32, 9_000_000_000, 0, 25_000_000),
                    (participants[1], 'b' * 32, 9_000_000_000, 0, 25_000_000),
                ),
            )

    def test_release_uses_absolute_deadline_and_authorizes_only_exact_binding(self):
        ticket = self.schedule()
        self.assertFalse(self.ledger.release(ticket, 99, self.binding))
        self.assertIs(self.ledger.phase(ticket), LiveStartPhase.SCHEDULED)
        self.assertTrue(self.ledger.release(ticket, 100, self.binding))
        self.assertIs(self.ledger.phase(ticket), LiveStartPhase.RELEASED)
        self.assertTrue(self.ledger.authorizes_admission(ticket, self.binding))
        self.assertFalse(self.ledger.authorizes_admission(
            ticket, replace(self.binding, state_revision=13)))
        self.assertFalse(self.ledger.release(ticket, 100, self.binding))

    def test_consumption_binds_the_single_playing_revision(self):
        ticket = self.schedule()
        self.assertTrue(self.ledger.release(ticket, 100, self.binding))
        consumed = replace(self.binding, state_revision=self.binding.state_revision + 1)
        self.assertTrue(self.ledger.consume(ticket, 100, self.binding, consumed))
        self.assertIs(self.ledger.phase(ticket), LiveStartPhase.CONSUMED)
        self.assertFalse(self.ledger.authorizes_admission(ticket, self.binding))
        self.assertTrue(self.ledger.authorizes_admission(ticket, consumed))
        self.assertFalse(self.ledger.consume(ticket, 100, self.binding, consumed))

    def test_coordinated_start_requires_both_receipts_before_early_release(self):
        ticket = self.reserve_and_ack()
        self.assertTrue(self.ledger.schedule(
            ticket, self.qualification(200), self.pipeline_qualification(200), 50,
            arming_deadline_ns=100))
        for participant in self.binding.participants:
            self.assertTrue(self.ledger.acknowledge_start(
                ticket, participant, 60, arming_deadline_ns=100, presentation_ns=200))
        self.assertFalse(self.ledger.release(ticket, 99, self.binding))
        self.assertTrue(self.ledger.release(ticket, 100, self.binding))
        consumed = replace(self.binding, state_revision=13)
        self.assertTrue(self.ledger.consume(ticket, 103, self.binding, consumed))
        self.assertFalse(self.ledger.commit_expired(ticket, 105))
        self.assertEqual(self.ledger.deadline(ticket), 200)
        self.assertTrue(self.ledger.acknowledge_start(
            ticket, 'headset-a', 106, arming_deadline_ns=100, presentation_ns=200))
        self.assertTrue(self.ledger.commit_expired(ticket, 106))
        self.assertTrue(ticket.revoked)

    def test_missing_late_or_wrong_plan_receipt_cannot_release(self):
        ticket = self.reserve_and_ack()
        self.assertTrue(self.ledger.schedule(
            ticket, self.qualification(200), self.pipeline_qualification(200), 50,
            arming_deadline_ns=100))
        for participant, arming, presentation, now in (
                ('observer', 100, 200, 60), ('headset-a', 99, 200, 60),
                ('headset-a', 100, 201, 60), ('headset-a', 100, 200, 100)):
            self.assertFalse(self.ledger.acknowledge_start(
                ticket, participant, now, arming_deadline_ns=arming,
                presentation_ns=presentation))
        self.assertFalse(self.ledger.release(ticket, 100, self.binding))
        self.assertTrue(ticket.revoked)
        self.assertEqual(self.ledger.reason(ticket), 'participant_lost')

    def test_arming_deadline_leaves_a_bounded_commit_window_before_presentation(self):
        ticket = self.reserve_and_ack()
        for cutoff in (True, 50, 95, 100, 101):
            self.assertFalse(self.ledger.schedule(
                ticket, self.qualification(100), self.pipeline_qualification(100), 50,
                arming_deadline_ns=cutoff))
        self.assertIs(self.ledger.phase(ticket), LiveStartPhase.PREPARING)

    def test_consumption_rejects_late_or_wrong_revision_without_authorizing(self):
        ticket = self.schedule()
        self.assertTrue(self.ledger.release(ticket, 100, self.binding))
        wrong_revision = replace(self.binding, state_revision=self.binding.state_revision + 2)
        self.assertFalse(self.ledger.consume(ticket, 100, self.binding, wrong_revision))
        self.assertFalse(self.ledger.consume(
            ticket, 106, self.binding,
            replace(self.binding, state_revision=self.binding.state_revision + 1)))
        self.assertIs(self.ledger.phase(ticket), LiveStartPhase.REVOKING)

    def test_late_release_revokes_without_sliding_deadline_or_fallback(self):
        ticket = self.schedule(target=100)
        self.assertFalse(self.ledger.release(ticket, 106, self.binding))
        self.assertIs(self.ledger.phase(ticket), LiveStartPhase.REVOKING)
        self.assertEqual(self.ledger.reason(ticket), 'missed_deadline')
        self.assertFalse(self.ledger.authorizes_admission(ticket, self.binding))
        self.assertFalse(self.ledger.schedule(
            ticket, self.qualification(200),
            self.pipeline_qualification(200, observed=50), 106))

    def test_release_clock_regression_revokes_ticket(self):
        ticket = self.schedule(target=100)
        self.assertFalse(self.ledger.release(ticket, 49, self.binding))
        self.assertIs(self.ledger.phase(ticket), LiveStartPhase.REVOKING)
        self.assertEqual(self.ledger.reason(ticket), 'clock_regression')

    def test_stale_state_binding_revokes_before_release(self):
        ticket = self.schedule()
        changed = replace(self.binding, media_generation=4)
        self.assertFalse(self.ledger.release(ticket, 100, changed))
        self.assertIs(self.ledger.phase(ticket), LiveStartPhase.REVOKING)
        self.assertEqual(self.ledger.reason(ticket), 'stale_binding')

    def test_stale_completion_cannot_change_replacement_ticket(self):
        old = self.ledger.reserve(self.binding)
        self.assertTrue(self.ledger.revoke(old, 'state_changed'))
        self.assertTrue(self.ledger.acknowledge_teardown(old))
        current = self.ledger.reserve(replace(self.binding, state_revision=13))
        self.assertFalse(self.ledger.release(old, 500, old.binding))
        self.assertIs(self.ledger.phase(current), LiveStartPhase.PREPARING)

    def test_quarantine_blocks_replacement_until_confirmed_teardown(self):
        ticket = self.ledger.reserve(self.binding)
        self.assertTrue(self.ledger.quarantine(ticket))
        self.assertFalse(self.ledger.resolve_quarantine(
            ticket, teardown_confirmed=False))
        with self.assertRaisesRegex(RuntimeError, 'still owned'):
            self.ledger.reserve(self.binding)
        self.assertTrue(self.ledger.resolve_quarantine(
            ticket, teardown_confirmed=True))
        self.assertIsNone(self.ledger.phase(ticket))
        self.assertEqual(self.ledger.reserve(self.binding).generation, 2)

    def test_explicit_revoke_clears_acknowledgements_and_requires_exact_ack(self):
        ticket = self.reserve_and_ack()
        self.assertTrue(self.ledger.revoke(ticket, 'participant_lost'))
        self.assertFalse(self.ledger.authorizes_admission(ticket, self.binding))
        self.assertFalse(self.ledger.schedule(
            ticket, self.qualification(), self.pipeline_qualification(), 50))
        self.assertFalse(self.ledger.acknowledge_teardown(
            replace(ticket, generation=ticket.generation + 1)))
        self.assertTrue(self.ledger.acknowledge_teardown(ticket))
        self.assertIsNone(self.ledger.phase(ticket))


if __name__ == '__main__':
    unittest.main()
