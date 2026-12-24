# This file is part of the carrier_send_shipments_mrw module for Tryton.
# The COPYRIGHT file at the top level of this repository contains the full
# copyright notices and license terms.
from trytond.model import fields
from trytond.pool import PoolMeta
from trytond.pyson import Eval, Not, Equal
from trytond.i18n import gettext
from trytond.exceptions import UserError

from .utils import MRWClient

PRODUCTION_URL = 'https://sagec.mrw.es/MRWEnvio.asmx'
TEST_URL = 'https://sagec-test.mrw.es/MRWEnvio.asmx'


class CarrierApi(metaclass=PoolMeta):
    __name__ = 'carrier.api'
    mrw_franchise = fields.Char('Franchise', states={
            'required': Eval('method') == 'mrw',
        }, help='MRW franchise')
    mrw_subscriber = fields.Char('Subscriber', states={
            'required': Eval('method') == 'mrw',
        }, help='MRW subscriber')
    mrw_department = fields.Char('Department', help='MRW department')
    mrw_cod_fee_payer = fields.Selection([
        ('O', 'Sender'),
        ('D', 'Recipient'),
        ], 'Cash on Delivery Fee Payer', sort=False, states={
            'required': Eval('method') == 'mrw',
        })

    @staticmethod
    def default_mrw_cod_fee_payer():
        return 'O'

    @classmethod
    def __setup__(cls):
        super().__setup__()
        readonly = cls.url.states.get('readonly', False)
        cls.url.states = {
            **cls.url.states,
            'readonly': readonly | (Eval('method') == 'mrw'),
            }

    @fields.depends(methods=['on_change_debug'])
    def on_change_method(self):
        self.on_change_debug()

    @fields.depends('method', 'debug')
    def on_change_debug(self):
        if self.method == 'mrw':
            self.url = TEST_URL if self.debug else PRODUCTION_URL

    @classmethod
    def get_carrier_app(cls):
        'Add Carrier MRW APP'
        res = super(CarrierApi, cls).get_carrier_app()
        res.append(('mrw', 'MRW'))
        return res

    @classmethod
    def view_attributes(cls):
        return super(CarrierApi, cls).view_attributes() + [
            ('//page[@id="mrw"]', 'states', {
                    'invisible': Not(Equal(Eval('method'), 'mrw')),
                    })]

    def mrw_client(self):
        return MRWClient(
            self.url, self.username, self.password, self.mrw_franchise,
            self.mrw_subscriber, self.mrw_department, timeout=self.timeout)

    @classmethod
    def test_mrw(cls, api):
        message = api.mrw_client().test_connection()
        raise UserError(gettext(
                'carrier_send_shipments_mrw.msg_mrw_test_connection',
                message=message))
