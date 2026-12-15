# This file is part of the carrier_send_shipments_mrw module for Tryton.
# The COPYRIGHT file at the top level of this repository contains
# the full copyright notices and license terms.
import binascii
import logging
import tempfile
from xml.parsers.expat import ExpatError

from trytond.exceptions import UserError
from trytond.i18n import gettext
from trytond.model import fields
from trytond.modules.carrier_send_shipments.tools import unaccent, unspaces
from trytond.pool import Pool, PoolMeta
from trytond.transaction import Transaction

logger = logging.getLogger(__name__)


class ShipmentOut(metaclass=PoolMeta):
    __name__ = 'stock.shipment.out'

    @classmethod
    def send_mrw(cls, api, shipments):
        pool = Pool()
        CarrierApi = pool.get('carrier.api')
        Date = pool.get('ir.date')

        references = []
        labels = []
        errors = []
        default_service = CarrierApi.get_default_carrier_service(api)
        phones = {}
        for shipment in shipments:
            address = shipment.delivery_address
            mechanism = address.contact_mechanism_get({'mobile', 'phone'})
            phone = unspaces(mechanism.value if mechanism else '')
            if not phone:
                raise UserError(gettext(
                        'carrier_send_shipments_mrw.msg_no_customer_phone',
                        name=shipment.number))
            phones[shipment] = phone

        client = api.mrw_client()
        for shipment in shipments:
            service = (shipment.carrier_service or shipment.carrier.service
                or default_service)
            if not service:
                errors.append(gettext(
                        'carrier_send_shipments_mrw.msg_mrw_add_services'))
                continue

            code = shipment.number
            if api.reference_origin and shipment.origin:
                code = shipment.origin.rec_name
            address = shipment.delivery_address
            contact = unaccent(address.party_name or shipment.customer.name)
            data = {
                'via': unaccent(address.street),
                'codigo_postal': address.postal_code,
                'poblacion': unaccent(address.city),
                'nif': shipment.customer.identifier_code,
                'nombre': unaccent(shipment.customer.name),
                'telefono': phones[shipment],
                'contacto': contact,
                'atencion_de': contact,
                'observaciones': unaccent(shipment.carrier_note),
                'fecha': Date.today().strftime('%d/%m/%Y'),
                'referencia': code,
                'codigo_servicio': str(service.code),
                'bultos': shipment.number_packages or 1,
                }
            if api.weight:
                data['peso'] = str(max(1, round(shipment.carrier_weight or 0)))
            if getattr(shipment, 'carrier_cashondelivery', False):
                price = shipment.carrier_cashondelivery_price
                data['reembolso'] = 'O'
                data['importe_reembolso'] = str(price).replace('.', ',')

            try:
                reference, error = client.create(data)
            except (ExpatError, LookupError, AttributeError):
                # MRW also fails when NumeroEnvio is missing or empty.
                logger.exception('Invalid MRW response for %s', shipment.number)
                errors.append(gettext(
                        'carrier_send_shipments_mrw.msg_mrw_invalid_response',
                        name=shipment.rec_name))
                continue
            if not reference:
                if error:
                    message = gettext(
                        'carrier_send_shipments_mrw.msg_mrw_not_send_error',
                        name=shipment.rec_name, error=error)
                else:
                    message = gettext(
                        'carrier_send_shipments_mrw.msg_mrw_not_send',
                        name=shipment.rec_name)
                logger.error(message)
                errors.append(message)
                continue

            cls.write([shipment], {
                    'carrier_tracking_ref': reference,
                    'carrier_tracking_label': None,
                    'carrier_printed': False,
                    'carrier_service': service.id,
                    'carrier_delivery': True,
                    'carrier_send_date': cls.get_carrier_date(),
                    'carrier_send_employee': cls.get_carrier_employee() or None,
                    })
            references.append(shipment.number)
            shipment_labels = cls.print_labels_mrw(api, [shipment])
            if shipment_labels:
                labels.extend(shipment_labels)
            else:
                errors.append(gettext(
                        'carrier_send_shipments_mrw.msg_mrw_not_label',
                        name=shipment.rec_name))

        return references, labels, errors

    @classmethod
    def print_labels_mrw(cls, api, shipments):
        labels = []
        dbname = Transaction().database.name
        for shipment in shipments:
            for label in cls.get_labels_mrw(api, [shipment]):
                with tempfile.NamedTemporaryFile(
                        prefix='%s-mrw-%s-' % (
                            dbname, shipment.carrier_tracking_ref),
                        suffix='.pdf', delete=False) as temp:
                    temp.write(label)
                cls.write([shipment], {
                        'carrier_tracking_label': fields.Binary.cast(label),
                        'carrier_printed': True,
                        })
                labels.append(temp.name)
        return labels

    @classmethod
    def get_labels_mrw(cls, api, shipments):
        labels = []
        client = api.mrw_client()
        for shipment in shipments:
            reference = shipment.carrier_tracking_ref
            if not reference:
                logger.error('Missing MRW reference for %s', shipment.number)
                continue
            try:
                label = client.label({'numero': reference})
            except (ExpatError, binascii.Error, ValueError):
                logger.exception('Invalid MRW label for %s', shipment.number)
                continue
            if label:
                labels.append(label)
            else:
                logger.error('Missing MRW label for %s', shipment.number)
        return labels
