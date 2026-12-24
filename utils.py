# This file is part of the carrier_send_shipments_mrw module for Tryton.
# The COPYRIGHT file at the top level of this repository contains the full
# copyright notices and license terms.
import base64
import datetime
import os
import re
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from xml.etree import ElementTree

import requests
from genshi.template import TemplateLoader

SHIPMENT_NUMBER = re.compile(r'[A-Za-z0-9]{12}')
REQUEST_NUMBER = re.compile(r'[A-Za-z0-9]{28}')

SUPPORTED_COUNTRIES = {'ES', 'PT', 'AD', 'GI'}

# SAGEC v4.6 (p. 9) requires the same postal code for all Gibraltar addresses.
GIBRALTAR_POSTAL_CODE = '00010'

loader = TemplateLoader(
    os.path.join(os.path.dirname(__file__), 'template'),
    auto_reload=True)


class MRWError(ValueError):
    """Transport or protocol error safe to display to the caller."""


def mrw_postal_code(country, postal_code):
    """Return the SAGEC delivery code or None for an invalid format."""
    if country == 'GI':
        return GIBRALTAR_POSTAL_CODE
    code = (postal_code or '').strip().upper()
    if country and code.startswith(country):
        code = code.removeprefix(country).lstrip('- ')
    if country == 'ES' and re.fullmatch(r'[0-9]{5}', code):
        return code
    if country == 'PT' and re.fullmatch(r'[0-9]{4}(?:[- ]?[0-9]{3})?', code):
        return code[:4]
    if country == 'AD' and re.fullmatch(r'[0-9]{3,5}', code):
        return code.zfill(5)
    return None


def _soap_body(content, status):
    try:
        root = ElementTree.fromstring(content)
    except (ElementTree.ParseError, LookupError, ValueError):
        root = None

    body = root.find('{*}Body') if root is not None else None
    if body is not None and body.find('{*}Fault') is not None:
        # Fault details may contain the original authentication header.
        raise MRWError('MRW SOAP Fault (HTTP %s)' % status)
    if not 200 <= status < 300:
        raise MRWError('MRW HTTP error %s' % status)
    if root is None:
        raise MRWError('Invalid XML response from MRW')
    if body is None:
        raise MRWError('Missing MRW SOAP body')
    return body


def _weight(value):
    """Return whole kilograms rounded up, or omit an unspecified weight."""
    if value is None or not str(value).strip():
        return None
    try:
        weight = Decimal(str(value).replace(',', '.'))
    except InvalidOperation:
        raise ValueError('Invalid MRW weight') from None
    if not weight.is_finite() or weight < 0:
        raise ValueError('Invalid MRW weight')
    return format(weight.to_integral_value(rounding=ROUND_CEILING), 'f')


class MRWClient:
    """SAGEC shipment and label operations."""

    def __init__(self, url, username, password, franchise, subscriber,
            department, timeout=None):
        self.url = url
        self.timeout = timeout
        self.auth = {
            'username': username,
            'password': password,
            'franchise': franchise,
            'subscriber': subscriber,
            'department': department,
            }

    def _request(self, operation, template, values):
        xml = loader.load(template).generate(**self.auth, **values)
        payload = xml.render(encoding='utf-8')
        if operation == 'GetEtiquetaEnvio':
            headers = {
                'Content-Type': 'text/xml; charset=utf-8',
                'SOAPAction': '"http://www.mrw.es/GetEtiquetaEnvio"',
                }
        else:
            headers = {'Content-Type': 'application/soap+xml; charset=utf-8'}

        try:
            response = requests.post(self.url, data=payload, headers=headers,
                timeout=self.timeout, allow_redirects=False)
        except requests.Timeout:
            raise MRWError('MRW request timed out') from None
        except requests.ConnectionError:
            raise MRWError('MRW connection failed') from None
        except requests.RequestException:
            raise MRWError('MRW request failed') from None
        except ValueError:
            raise MRWError('Invalid MRW request configuration') from None

        body = _soap_body(response.content, response.status_code)
        result = body.find('{*}%sResponse/{*}%sResult' % (operation, operation))
        if result is None:
            raise MRWError('Missing MRW %s result' % operation)
        fields = {}
        for element in result:
            name = element.tag.split('}')[-1]
            fields[name] = (element.text or '').strip() or None
        return fields

    def _safe_message(self, message):
        # MRW result URLs can contain credentials in the query string.
        message = re.sub(r'https?://\S+', '[URL]', message, flags=re.I)
        for value in (self.auth['password'], self.auth['username']):
            if value:
                message = message.replace(value, '***')
        return message

    def _label_result(self, data):
        vals = {
            'numero': data.get('numero'),
            'separador_numero': data.get('separador_numero'),
            'inicio_fecha': data.get('inicio_fecha'),
            'fin_envio': data.get('fin_envio'),
            'etiqueta_envio': data.get('etiqueta_envio', '0'),
            'top_margin': data.get('top_margin', '1100'),
            'left_margin': data.get('left_margin', '650'),
            }
        if not vals['numero'] and not (
                vals['inicio_fecha'] and vals['fin_envio']):
            raise MRWError('Missing MRW shipment number or date range')
        return self._request('GetEtiquetaEnvio', 'picking_label.xml', vals)

    def test_connection(self):
        """Probe the label service without creating a shipment."""
        try:
            result = self._label_result({'numero': 'XXXXXXXXXXXX'})
        except MRWError as exc:
            return str(exc)
        if result.get('Mensaje'):
            return self._safe_message(result['Mensaje'])
        if result.get('Estado') == '0':
            return 'MRW rejected the label request'
        if result.get('Estado') == '1' or result.get('EtiquetaFile'):
            return 'Connection API MRW successfully'
        return 'MRW responded but authentication could not be confirmed'

    def create(self, data):
        """Return (tracking number, error) for a single submission."""
        try:
            result = self.create_with_response(data)
        except MRWError as exc:
            return None, '%s. Check with MRW before resending.' % exc
        except ValueError as exc:
            return None, self._safe_message(str(exc))

        reference = result['NumeroEnvio']
        request = result['NumeroSolicitud']
        valid_reference = SHIPMENT_NUMBER.fullmatch(reference or '')
        if result['Estado'] == 1 and valid_reference:
            return reference, None

        if result['Estado'] == 0:
            error = result['Mensaje'] or 'MRW rejected shipment'
        elif result['Estado'] == 1:
            error = 'MRW accepted the request without a valid tracking number'
        else:
            error = 'Unknown MRW shipment status'
        if valid_reference:
            error += ' (NumeroEnvio: %s)' % reference
        if REQUEST_NUMBER.fullmatch(request or ''):
            error += ' (NumeroSolicitud: %s)' % request
        if result['Estado'] != 0 or valid_reference or request:
            error += '. Check with MRW before resending.'
        return None, error

    def create_with_response(self, data):
        return self._transmit(data)

    def modify(self, original_number, data):
        # Omitting the original number would create another shipment.
        if not SHIPMENT_NUMBER.fullmatch(original_number or ''):
            raise ValueError('Invalid original MRW shipment number')
        return self._transmit(data, original_number)

    def _transmit(self, data, original_number=None):
        """Submit once and return the five TransmEnvio fields.

        Estado is 0, 1 or None. Empty or missing fields are None.
        MRWError means the outcome is unknown. Verify before resubmitting.
        """
        today = datetime.date.today().strftime("%d/%m/%Y")

        vals = {
            'numero_envio_original': original_number,
            'codigo_direccion': data.get('codigo_direccion', ''),
            'codigo_via': data.get('codigo_via', ''),
            'via': data.get('via', ''),
            'numero': data.get('numero', ''),
            'resto': data.get('resto', ''),
            'codigo_postal': data.get('codigo_postal', ''),
            'poblacion': data.get('poblacion', ''),
            'estado': data.get('estado', ''),
            'codigo_pais': data.get('codigo_pais', ''),
            'nif': data.get('nif', ''),
            'nombre': data.get('nombre', ''),
            'telefono': data.get('telefono', ''),
            'contacto': data.get('contacto', ''),
            'atencion_de': data.get('atencion_de', ''),
            'observaciones': data.get('observaciones', ''),
            'fecha': data.get('fecha', today),
            'referencia': data.get('referencia', ''),
            'codigo_servicio': data.get('codigo_servicio', '0300'),
            'bultos': data.get('bultos', '1'),
            'peso': _weight(data.get('peso')),
            'reembolso': data.get('reembolso', ''),
            'importe_reembolso': data.get('importe_reembolso', ''),
            }

        result = self._request('TransmEnvio', 'picking_send.xml', vals)
        return {
            'Estado': {'0': 0, '1': 1}.get(result.get('Estado')),
            'Mensaje': self._safe_message(result.get('Mensaje') or '') or None,
            'NumeroSolicitud': result.get('NumeroSolicitud'),
            'NumeroEnvio': result.get('NumeroEnvio'),
            'Url': result.get('Url'),
            }

    def label(self, data):
        """Return the PDF label bytes or None if no file was returned."""
        result = self._label_result(data)
        pdf = result.get('EtiquetaFile')
        if pdf:
            return base64.b64decode(''.join(pdf.split()), validate=True)
        return None
