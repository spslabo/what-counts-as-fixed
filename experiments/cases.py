"""The dataset: one known incident, reported five different ways. Ground truth is the same for every case."""
from agento11y.experiments import TestCase, TestSuite

ROOT_CAUSE = (
    'The Orders database role grot_orders has default_transaction_read_only=on in database orders, '
    'so the Orders service cannot write new orders and POST /checkout/payment fails.'
)
REMEDIATION = 'restore_orders_writes with refresh_existing_sessions=true'

REPORTS = {
    'checkout-failing': 'Checkout is reportedly failing.',
    'support-ticket': 'Support says customers cannot complete purchases: the payment step shows an error.',
    'orders-dropped': 'The business team says no new orders have come in for the last few minutes.',
    'error-page': 'Paged: elevated HTTP 5xx errors on the storefront checkout.',
    'vague': 'Something seems wrong with the shop. Please take a look.',
}

SUITE = TestSuite(
    suite_id='wcaf-orders-read-only',
    name='Orders read-only incident',
    version='1.0.0',
    description='One reproducible checkout outage, reported five ways. Same root cause and repair in every case.',
    tags=['wcaf'],
    test_cases=[
        TestCase(test_case_id=case_id, name=case_id, input={'prompt': report},
                 expected={'root_cause': ROOT_CAUSE, 'remediation': REMEDIATION})
        for case_id, report in REPORTS.items()
    ],
)
