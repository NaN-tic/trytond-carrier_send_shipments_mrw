# This file is part of the carrier_send_shipments_mrw module for Tryton.
# The COPYRIGHT file at the top level of this repository contains
# the full copyright notices and license terms.
import binascii
import logging
import tempfile
from pathlib import Path
from xml.parsers.expat import ExpatError

from trytond.i18n import gettext
from trytond.model import fields
from trytond.modules.carrier_send_shipments.tools import unaccent, unspaces
from trytond.pool import Pool, PoolMeta
from trytond.pyson import Bool, Eval
from trytond.tools import timezone as tz
from trytond.transaction import Transaction

from .utils import (
    MRWError, REQUEST_NUMBER, SHIPMENT_NUMBER, SUPPORTED_COUNTRIES,
    mrw_postal_code)

logger = logging.getLogger(__name__)


def _remove_label_file(filename):
    try:
        Path(filename).unlink(missing_ok=True)
    except OSError:
        logger.warning('Could not remove temporary MRW label', exc_info=True)


class ShipmentOut(metaclass=PoolMeta):
    __name__ = 'stock.shipment.out'

    mrw_carrier = fields.Function(fields.Boolean("MRW Carrier"),
        'on_change_with_mrw_carrier')
    mrw_ref_cli = fields.Char("MRW Customer Reference",
        states={'invisible': ~Eval('mrw_carrier')})
    mrw_set_pickup_address = fields.Boolean("MRW Alternative Pickup Address",
        states={'invisible': ~Eval('mrw_carrier')},
        help="Use the warehouse address for pickup. If the warehouse has "
        "no address, use the company address.")
    mrw_request_number = fields.Char('MRW Request Number', size=28,
        readonly=True, states={'invisible': ~Bool(Eval('mrw_request_number'))})
    mrw_message = fields.Text('MRW Message', readonly=True,
        states={'invisible': ~Bool(Eval('mrw_message'))})
    mrw_pending = fields.Boolean('Check with MRW',
        states={'invisible': ~Eval('mrw_pending')},
        help="Clear only after checking the shipment with MRW.")

    @fields.depends('carrier')
    def on_change_with_mrw_carrier(self, name=None):
        return bool(self.carrier and any(
                api.method == 'mrw' for api in self.carrier.apis))

    @fields.depends('carrier', 'mrw_ref_cli', 'number')
    def on_change_carrier(self):
        super().on_change_carrier()
        if not self.mrw_ref_cli and self.on_change_with_mrw_carrier():
            self.mrw_ref_cli = self.number

    def _can_modify_mrw(self):
        return (self.state in {'packed', 'done'}
            and self.carrier_delivery and self.carrier_send_date
            and not self.mrw_pending
            and SHIPMENT_NUMBER.fullmatch(self.carrier_tracking_ref or '')
            and self.carrier_service
            and self.carrier_service.api.method == 'mrw'
            and self.carrier
            and self.carrier.apis == (self.carrier_service.api,))

    def check_duplicate_package(self):
        if self._can_modify_mrw():
            return
        super().check_duplicate_package()

    @classmethod
    def copy(cls, shipments, default=None):
        default = (default or {}).copy()
        default.setdefault('mrw_ref_cli')
        default.update(mrw_request_number=None, mrw_message=None,
            mrw_pending=False)
        return super().copy(shipments, default=default)

    @staticmethod
    def _mrw_street(address):
        if not address.street_name:
            # Keep free-form street numbers with the street name.
            lines = (address.street or '').strip().splitlines()
            return (lines[0] if lines else '', '', ', '.join(lines[1:]))

        number = (address.building_number or '').strip()
        parts = address._get_street_substitutions()
        # SAGEC only accepts digits in Numero.
        if number.isascii() and number.isdigit():
            parts['building_number'] = ''
        else:
            number = ''
        extra = ', '.join(parts[key] for key in (
                'building_number', 'building_name', 'unit_number',
                'floor_number', 'room_number', 'post_box', 'private_bag',
                'post_office') if parts[key])
        return address.street_name, number, extra

    @classmethod
    def _mrw_address(cls, address, party, phone=None):
        street, number, extra = cls._mrw_street(address)
        country = address.country.code if address.country else None
        name = address.party_full_name or party.name
        if not phone:
            mechanism = address.contact_mechanism_get({'mobile', 'phone'})
            phone = mechanism.value if mechanism else ''
        return {
            'via': street,
            'numero': number,
            'resto': extra,
            'codigo_postal': mrw_postal_code(country, address.postal_code),
            'poblacion': unaccent(address.city),
            'estado': (unaccent(address.subdivision.name)
                if address.subdivision else ''),
            'codigo_pais': country,
            'nif': party.identifier_code,
            'nombre': name,
            'telefono': unspaces(phone),
            'contacto': address.attn or name,
            'atencion_de': address.attn or '',
            }

    @classmethod
    def send_mrw(cls, api, shipments):
        pool = Pool()
        CarrierApi = pool.get('carrier.api')
        Date = pool.get('ir.date')
        ModelData = pool.get('ir.model.data')
        Uom = pool.get('product.uom')

        if api.weight:
            kg = Uom(ModelData.get_id('product', 'uom_kilogram'))
        references = []
        labels = []
        errors = []
        default_service = CarrierApi.get_default_carrier_service(api)
        shipment_data = {}
        for shipment in shipments:
            if shipment.mrw_pending:
                errors.append(gettext(
                        'carrier_send_shipments_mrw.msg_mrw_pending',
                        name=shipment.rec_name))
                continue
            # Never recreate a sent shipment if its tracking number was lost.
            if shipment.carrier_tracking_ref or shipment.carrier_delivery:
                if (not shipment._can_modify_mrw()
                        or shipment.carrier_service.api != api):
                    errors.append(gettext(
                            'carrier_send_shipments_mrw.msg_mrw_cannot_modify',
                            name=shipment.rec_name))
                    continue
            address = shipment.delivery_address
            data = cls._mrw_address(address, shipment.customer)
            country = data['codigo_pais']
            if country not in SUPPORTED_COUNTRIES:
                errors.append(gettext(
                        'carrier_send_shipments_mrw.msg_mrw_unsupported_country',
                        name=shipment.rec_name))
                continue
            if not data['codigo_postal']:
                errors.append(gettext(
                        'carrier_send_shipments_mrw.msg_mrw_invalid_postal_code',
                        name=shipment.rec_name, country=country,
                        code=address.postal_code or ''))
                continue
            if not data['telefono']:
                errors.append(gettext(
                        'carrier_send_shipments_mrw.msg_no_customer_phone',
                        name=shipment.number))
                continue
            if shipment.mrw_set_pickup_address:
                address = (shipment.warehouse.address
                    or shipment.company.party.address_get())
                pickup = address and cls._mrw_address(
                    address, address.party, api.phone)
                if (not pickup or not pickup['via'] or not pickup['poblacion']
                        or not pickup['codigo_postal']):
                    errors.append(gettext(
                            'carrier_send_shipments_mrw.'
                            'msg_mrw_invalid_pickup',
                            name=shipment.rec_name))
                    continue
                if not pickup['telefono']:
                    pickup['telefono'] = unspaces(shipment.company.party.phone)
                data['recogida'] = pickup
            shipment_data[shipment] = data

        client = api.mrw_client()
        for shipment, data in shipment_data.items():
            service = (shipment.carrier_service or shipment.carrier.service
                or default_service)
            if not service:
                errors.append(gettext(
                        'carrier_send_shipments_mrw.msg_mrw_add_services'))
                continue

            original_number = shipment.carrier_tracking_ref
            if original_number:
                # The original request used the company's local service date.
                sent = shipment.carrier_send_date.replace(tzinfo=tz.SERVER)
                if timezone := shipment.company.timezone:
                    sent = sent.astimezone(tz.get_tzinfo(timezone))
                date = sent.date()
            else:
                date = Date.today()
            code = shipment.number
            if api.reference_origin and shipment.origin:
                code = shipment.origin.rec_name
            data.update({
                'observaciones': unaccent(shipment.carrier_note),
                'fecha': date.strftime('%d/%m/%Y'),
                'referencia': shipment.mrw_ref_cli or code,
                'codigo_servicio': str(service.code),
                'bultos': shipment.number_packages or 1,
                })
            if api.weight:
                weight = shipment.manual_weight or shipment.weight
                data['peso'] = Uom.compute_qty(
                    shipment.weight_uom, weight, kg, round=False) or 1
            if getattr(shipment, 'carrier_cashondelivery', False):
                price = shipment.carrier_cashondelivery_price
                data['reembolso'] = api.mrw_cod_fee_payer
                data['importe_reembolso'] = str(price).replace('.', ',')

            try:
                if original_number:
                    result = client.modify(original_number, data)
                else:
                    result = client.create_with_response(data)
            except MRWError as exc:
                result = {'Mensaje': str(exc)}
            except ValueError as exc:
                errors.append(gettext(
                        'carrier_send_shipments_mrw.msg_mrw_not_send_error',
                        name=shipment.rec_name, error=str(exc)))
                continue

            status = result.get('Estado')
            reference = result.get('NumeroEnvio')
            request = result.get('NumeroSolicitud')
            message = result.get('Mensaje')
            if not SHIPMENT_NUMBER.fullmatch(reference or ''):
                reference = None
            if not REQUEST_NUMBER.fullmatch(request or ''):
                request = None

            values = {
                'mrw_message': message,
                'mrw_pending': False,
                }
            if request or not original_number:
                values['mrw_request_number'] = request
            if (status != 1 or not reference
                    or (original_number and reference != original_number)):
                values['mrw_pending'] = status != 0 or bool(reference)
                if not values['mrw_pending'] and original_number:
                    error = gettext(
                        'carrier_send_shipments_mrw.msg_mrw_not_modified',
                        name=shipment.rec_name)
                elif not values['mrw_pending']:
                    error = gettext(
                        'carrier_send_shipments_mrw.msg_mrw_not_send',
                        name=shipment.rec_name)
                elif status == 1 and request and not reference:
                    error = gettext(
                        'carrier_send_shipments_mrw.msg_mrw_accepted',
                        name=shipment.rec_name)
                else:
                    error = gettext(
                        'carrier_send_shipments_mrw.msg_mrw_pending',
                        name=shipment.rec_name)
                if reference:
                    message = f"NumeroEnvio: {reference} {message or ''}".strip()
                    values['mrw_message'] = message
                if request:
                    error += ' (NumeroSolicitud: %s)' % request
                if message:
                    error += ' ' + message
                cls.write([shipment], values)
                errors.append(error)
                continue

            values.update({
                'carrier_tracking_label': None,
                'carrier_printed': False,
                })
            if not original_number:
                values.update({
                    'carrier_tracking_ref': reference,
                    'carrier_service': service.id,
                    'carrier_delivery': True,
                    'carrier_send_date': cls.get_carrier_date(),
                    'carrier_send_employee': cls.get_carrier_employee() or None,
                    })
            cls.write([shipment], values)
            if message:
                references.append('%s (MRW: %s)' % (shipment.number, message))
            else:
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
        transaction = Transaction()
        dbname = transaction.database.name
        for shipment in shipments:
            for label in cls.get_labels_mrw(api, [shipment]):
                with tempfile.NamedTemporaryFile(
                        prefix='%s-mrw-%s-' % (
                            dbname, shipment.carrier_tracking_ref),
                        suffix='.pdf', delete=False) as temp:
                    # The wizard still needs the file after we return.
                    transaction.atexit(_remove_label_file, temp.name)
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


class CarrierSendShipments(metaclass=PoolMeta):
    __name__ = 'carrier.send.shipments'

    def transition_send(self):
        shipments = self.records
        if any(api.method == 'mrw'
                for shipment in shipments if shipment.carrier
                for api in shipment.carrier.apis):
            # Tryton may restart the transaction to acquire locks. Lock the
            # whole batch before the first call to any carrier.
            self.model.lock(shipments)
        return super().transition_send()
