from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

def get_checkpoint_serde():
    return JsonPlusSerializer(
        allowed_msgpack_modules=[
            ('models.customer_support_model', 'CustomerContext'),
            ('models.customer_support_model', 'Order'),
            ('models.customer_support_model', 'OrderItem'),
            ('models.customer_support_model', 'RefundRequest'),
            ('models.customer_support_model', 'ReturnedOrder'),
            ('models.customer_support_model', 'ReturnedOrderItem'),
            ('models.customer_support_model', 'Customer'),
            ('models.customer_support_model', 'ExchangeReturnReason'),
            ('models.customer_support_model', 'ExchangeOrReturnInput'),
            ('models.customer_support_model', 'OrderToReturn'),
            ('models.customer_support_model', 'ItemToReturn'),
            ('models.customer_support_model', 'OrderRefundStatus'),
            ('models.customer_support_model', 'ReturnRefundInitialDecision'),
        ]
    )