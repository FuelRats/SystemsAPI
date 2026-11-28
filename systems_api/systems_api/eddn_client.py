import zlib
import transaction
import zmq
import simplejson
import sys
import time
import os
import semver
import re
import asyncio
from datetime import datetime
import requests

import base64


# Anope 2.1 replaced XML-RPC with JSON-RPC. This shim keeps the existing
# proxy.command(service, source, cmd) call sites working by issuing a BotServ
# command over JSON-RPC. Endpoint + token come from config (rpc_proxy /
# rpc_token); every error is swallowed so a failed status report can never
# crash the ingester.
ProtocolError = requests.RequestException


class AnopeProxy:
    def __init__(self, url, token):
        self.url = url
        self.token = token

    def command(self, service, source, cmd):
        try:
            headers = {
                'Content-Type': 'application/json',
                'Authorization': 'Bearer ' + base64.b64encode(self.token.encode()).decode(),
            }
            payload = {
                'jsonrpc': '2.0',
                'method': 'anope.command',
                'params': [source, 'BotServ', cmd],
                'id': 1,
            }
            resp = requests.post(self.url, json=payload, headers=headers, timeout=10)
            resp.raise_for_status()
            result = resp.json()
            if result.get('error'):
                print(f"Anope JSON-RPC error (non-fatal): {result['error']}")
        except Exception as e:
            print(f"Anope JSON-RPC command failed (non-fatal): {e}")

from pyramid.paster import (
    get_appsettings,
    setup_logging,
)

from pyramid.scripts.common import parse_vars
from sqlalchemy import func
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm.exc import StaleDataError
from zope.sqlalchemy import mark_changed


from systems_api.models import (
    get_engine,
    get_session_factory,
    get_tm_session,
)

from systems_api.models.star import Star
from systems_api.models.system import System
from systems_api.models.stats import Stats
from systems_api.models.body import Body
from systems_api.models.carrier import Carrier
from systems_api.models.station import Station

__relayEDDN = 'tcp://eddn.edcd.io:9500'
__timeoutEDDN = 600000
__scoopable = ['K', 'G', 'B', 'F', 'O', 'A', 'M']

__EDSM_url = 'https://edsm.net/api-v1'
__allowedSchema = [
    "https://eddn.edcd.io/schemas/journal/1"
]

__blockedSoftware = [
    "ed-ibe (api)".casefold(),
    "ed central production server".casefold(),
    "eliteocr".casefold(),
    "regulatednoise__dj".casefold(),
    "ocellus - elite: dangerous assistant".casefold(),
    "eva".casefold()
]

BASEVERSION = re.compile(
    r"""[vV]?
        (?P<major>0|[1-9]\d*)
        (\.
        (?P<minor>0|[1-9]\d*)
        (\.
            (?P<patch>0|[1-9]\d*)
        )?
        )?
    """,
    re.VERBOSE,
)


def coerce(version):
    """
    Convert an incomplete version string into a semver-compatible VersionInfo
    object

    * Tries to detect a "basic" version string (``major.minor.patch``).
    * If not enough components can be found, missing components are
        set to zero to obtain a valid semver version.

    :param str version: the version string to convert
    :return: a tuple with a :class:`VersionInfo` instance (or ``None``
        if it's not a version) and the rest of the string which doesn't
        belong to a basic version.
    :rtype: tuple(:class:`VersionInfo` | None, str)
    """
    match = BASEVERSION.search(version)
    if not match:
        return version

    ver = {
        key: 0 if value is None else value
        for key, value in match.groupdict().items()
    }
    ver = str(semver.VersionInfo(**ver))
    return ver


def validsoftware(name, version):
    """
    Checks whether a EDDN actor is on our valid software list, and isn't a blocked version.
    :param name: Software name
    :param version: Version number
    :return:
    """
    if not name:
        return False
    if not version:
        return False
    ver = coerce(version)

    if name.casefold() == "e:d market connector".casefold():
        if semver.compare(ver, "2.4.9") < 0:
            print("Ignored old EDMC message.")
            return False
    if name.casefold() == "EDDiscovery".casefold():
        if semver.compare(ver, "9.1.1") < 0:
            print("Ignored old EDDiscovery message.")
            return False
    if name.casefold() == "EDDI".casefold():
        if semver.compare(ver, "2.4.5") < 0:
            print("Ignored old EDDI message.")
            return False
    if name.casefold() == "Moonlight".casefold():
        if semver.compare(ver, "1.3.4") < 0:
            print("Ignored old Moonlight message.")
            return False
    if name.casefold() in __blockedSoftware:
        print(f"Ignored blocked software {name}")
        return False
    return True


def get_count(q):
    count_q = q.statement.with_only_columns([func.count()]).order_by(None)
    count = q.session.execute(count_q).scalar()
    return count


async def update_stats(session, future):
    """
    Updates system statistics for /stats endpoint
    :param session: The DBSession
    :param future: Async future
    """
    print(f"                                                                                       "
          f"                      Update started: {datetime.now()}!\r", end='')
    startot = session.query(func.count(Star.id64)).scalar()
    systot = session.query(func.count(System.id64)).scalar()
    bodytot = session.query(func.count(Body.id64)).scalar()
    newstats = Stats(syscount=systot, starcount=startot, bodycount=bodytot,
                     lastupdate=int(time.time()))
    if session.query(Stats):
        session.query(Stats).delete()
    session.add(newstats)
    future.set_result('System statistics updated.')


def update_complete(future):
    """
    Callback for completed stats update
    :param future: Async future
    """
    print(f"                                                                                       "
          f"                      Update completed: {datetime.now()}!\r", end='')


def usage(argv):
    """
    Prints usage helpstring.
    :param argv: Args passed from system
    """
    cmd = os.path.basename(argv[0])
    print('usage: %s <config_uri> [var=value]\n'
          '(example: "%s development.ini")' % (cmd, cmd))
    sys.exit(1)


def main(argv=None):
    if argv is None:
        argv = sys.argv
    if len(argv) < 2:
        usage(argv)
    proxy = None
    serverurl = None
    config_uri = argv[1]
    options = parse_vars(argv[2:])
    setup_logging(config_uri)
    settings = get_appsettings(config_uri, options=options)
    engine = get_engine(settings)
    session_factory = get_session_factory(engine)
    session = get_tm_session(session_factory, transaction.manager)
    if 'rpc_proxy' in settings:
        serverurl = settings['rpc_proxy']
        proxy = AnopeProxy(serverurl, settings.get('rpc_token', ''))

    context = zmq.Context()
    subscriber = context.socket(zmq.SUB)

    subscriber.setsockopt(zmq.SUBSCRIBE, b"")
    subscriber.setsockopt(zmq.RCVTIMEO, __timeoutEDDN)
    starttime = time.time()
    lasthourly = time.time() - 3700  # Ensure we start by running the hourly once.

    messages = 0
    syscount = 0
    starcount = 0
    stationcount = 0
    failstar = 0
    failstation = 0
    totmsg = 0
    hmessages = 0
    if proxy:
        try:
            proxy.command("botserv", "Absolver", "say #rattech [SAPI]: EDDN client has started.")
        except ProtocolError as e:
            print(f"Failed to send start message to XMLRPC. {e.errmsg}")
        except TimeoutError as e:
            print(f"Failed to send start message to XMLRPC. {e.strerror}")
    while True:
        try:
            subscriber.connect(__relayEDDN)

            while True:
                __message = subscriber.recv()

                if not __message:
                    subscriber.disconnect(__relayEDDN)
                    break

                __message = zlib.decompress(__message)
                __json = simplejson.loads(__message)
                totmsg = totmsg + 1
                print(f"EDDN Client running. Messages: {messages:10} Stars: {starcount:10} Systems: {syscount:10} "
                      f" Stations: {stationcount:5} Missing systems: {failstar+failstation:10}\r",
                      end='')
                if validsoftware(__json['header']['softwareName'], __json['header']['softwareVersion']) \
                        and __json['$schemaRef'] in __allowedSchema:
                    hmessages = hmessages + 1
                    if proxy:
                        if time.time() > (starttime + 3600 * 24):
                            try:
                                session = get_tm_session(session_factory, transaction.manager)
                                startot = session.query(func.count(Star.id64)).scalar()
                                systot = session.query(func.count(System.id64)).scalar()
                                proxy.command("botserv", "Absolver", f"say #ratchat [\x0315SAPI\x03] Daily report: "
                                                                     f"{'{:,}'.format(messages)} messages processed"
                                                                     f", {'{:,}'.format(syscount)} new systems,"
                                                                     f"  {'{:,}'.format(starcount)} new stars."
                                                                     f" DB contains {'{:,}'.format(startot)} stars "
                                                                     f"and {'{:,}'.format(systot)} systems.")
                                messages = 0
                                syscount = 0
                                starcount = 0
                                failstar = 0
                                stationcount = 0
                                failstation = 0
                                starttime = time.time()
                            except TimeoutError:
                                print("XMLRPC call failed due to timeout, retrying in 320 seconds.")
                                starttime = starttime + 320
                            except ProtocolError as e:
                                print(f"XMLRPC call failed, skipping this update. {e.errmsg}")
                                starttime = time.time()
                        if time.time() > (lasthourly + 3600):
                            # print("Running stats update...")
                            loop = asyncio.get_event_loop()
                            future = asyncio.Future()
                            asyncio.ensure_future(update_stats(session, future))
                            future.add_done_callback(update_complete)
                            try:
                                loop.run_until_complete(future)
                                proxy.command(f"botserv", "Absolver", f"say #announcerdev [\x0315SAPI\x03] "
                                                                      f"Hourly report: {hmessages} messages, "
                                                                      f"{totmsg - hmessages} ignored.")
                                lasthourly = time.time()
                                hmessages = 0
                                totmsg = 0
                            except TimeoutError:
                                print("XMLRPC call failed due to timeout, retrying in one hour.")
                                lasthourly = time.time() + 3600
                            except ProtocolError as e:
                                print(f"XMLRPC call failed, skipping this update. {e.errmsg}")
                                lasthourly = time.time()

                    data = __json['message']
                    messages = messages + 1
                    if 'event' in data:
                        if data['event'] in {'Docked', 'CarrierJump'}:
                            if 'StationType' in data and data['StationType'] == 'FleetCarrier':
                                try:
                                    oldcarrier = session.query(Carrier).filter(Carrier.callsign
                                                                               == data['StationName']).one_or_none()
                                    # Consistency?! What's that? Bah.
                                    if oldcarrier:
                                        oldcarrier.marketId = data['MarketID']
                                        oldcarrier.systemName = data['StarSystem']
                                        oldcarrier.systemId64 = data['SystemAddress']
                                        oldcarrier.haveShipyard = True if 'shipyard' in data['StationServices'] \
                                            else False
                                        oldcarrier.haveOutfitting = True if 'outfitting' in data[
                                            'StationServices'] else False
                                        oldcarrier.haveMarket = True if 'commodities' in data['StationServices'] \
                                            else False
                                        oldcarrier.updateTime = data['timestamp']
                                    elif 'StationType' in data and data['StationType'] != 'FleetCarrier':
                                        newcarrier = Carrier(callsign=data['StationName'], marketId=data['MarketID'],
                                                             name=data['StationName'], updateTime=data['timestamp'],
                                                             systemName=data['StarSystem'],
                                                             systemId64=data['SystemAddress'],
                                                             haveShipyard=True if 'shipyard' in data['StationServices']
                                                             else False,
                                                             haveOutfitting=True if 'outfitting' in data['StationServices']
                                                             else False,
                                                             haveMarket=True if 'commodities' in data['StationServices']
                                                             else False
                                                             )
                                        session.add(newcarrier)
                                    transaction.commit()
                                except DataError as e:
                                    print(f"Failed to add a carrier! Invalid data passed: {e}")
                                    transaction.abort()
                                except KeyError as e:
                                    print(f"Invalid key in carrier data: {e}")
                                    print(data)
                                    print(
                                        f"Software: {__json['header']['softwareName']} "
                                        f"{__json['header']['softwareVersion']}")
                                    transaction.abort()
                            else:
                                try:
                                    #print(f"Got a station: {data}")
                                    # Station data, check if exists.
                                    oldstation = session.query(Station).filter(Station.name == data['StationName']).\
                                        filter(Station.systemName == data['StarSystem']).one_or_none()
                                    if oldstation:
                                        # print(f"Updating station {data['StationName']}")
                                        oldstation.updateTime = data['timestamp']
                                        oldstation.systemName = data['StarSystem']
                                        oldstation.systemId64 = data['SystemAddress']
                                        oldstation.haveShipyard = True if 'shipyard' in data['StationServices'] \
                                            else False
                                        oldstation.haveOutfitting = True if 'outfitting' in data['StationServices'] \
                                            else False
                                        oldstation.haveMarket = True if 'commodities' in data['StationServices'] \
                                            else False
                                        oldstation.haveRefuel = True if 'refuel' in data['StationServices'] \
                                            else False
                                        if 'StationState' in data:
                                            oldstation.stationState = data['StationState']
                                        mark_changed(session)
                                        transaction.commit()
                                    else:
                                        # New station, add it!
                                        newstation = Station(id64=data['MarketID'], name=data['StationName'],
                                                             distanceToArrival=data['DistFromStarLS'],
                                                             government=data['StationGovernment'],
                                                             economy=data['StationEconomy'],
                                                             haveMarket=True if 'commodities' in data['StationServices']
                                                             else False,
                                                             haveShipyard=True if 'shipyard' in data['StationServices']
                                                             else False,
                                                             haveOutfitting=True if 'outfitting' in data['StationServices']
                                                             else False,
                                                             otherServices=data['StationServices'],
                                                             updateTime=data['timestamp'],
                                                             systemId64=data['SystemAddress'],
                                                             systemName=data['StarSystem'],
                                                             stationState=data['StationState'] if 'StationState' in
                                                                                                  data else None,
                                                             )
                                        session.add(newstation)
                                        session.flush()
                                        stationcount += 1
                                except DataError as e:
                                    print(f"Failed to add a station! Invalid data passed: {e}")
                                    transaction.abort()
                                except KeyError as e:
                                    print(f"Invalid key in station data: {e}")
                                    transaction.abort()
                                except IntegrityError:
                                    failstation = failstation + 1
                                    transaction.abort()
                                except StaleDataError as e:
                                    print(f"Stale data error for {data['StationName']} in system {data['StarSystem']}: {str(e)}")
                                    # Clear the failed transaction first, or the session stays detached from the
                                    # transaction manager and later aborts leave its dirty objects behind.
                                    transaction.abort()

                                    if "expected to update" in str(e) and "were matched" in str(e):
                                        try:
                                            duplicates = session.query(Station).filter(
                                                Station.name == data['StationName'],
                                                Station.systemName == data['StarSystem']
                                            ).all()

                                            if duplicates and len(duplicates) > 1:
                                                print(f"Found {len(duplicates)} duplicate stations with name '{data['StationName']}' in system '{data['StarSystem']}'")

                                                newest = None
                                                newest_time = None

                                                for dup in duplicates:
                                                   if newest is None or (dup.updateTime and (newest_time is None or dup.updateTime > newest_time)):
                                                      newest = dup
                                                      newest_time = dup.updateTime

                                                for dup in duplicates:
                                                   if dup != newest:
                                                       session.delete(dup)

                                                newest.updateTime = data['timestamp']
                                                newest.systemId64 = data['SystemAddress']
                                                newest.haveShipyard = True if 'shipyard' in data['StationServices'] else False
                                                newest.haveOutfitting = True if 'outfitting' in data['StationServices'] else False
                                                newest.haveMarket = True if 'commodities' in data['StationServices'] else False
                                                newest.haveRefuel = True if 'refuel' in data['StationServices'] else False
                                                newest.type = data['StationType'] if 'StationType' in data else False
                                                if 'StationState' in data:
                                                    newest.stationState = data['StationState']

                                                mark_changed(session)
                                                transaction.commit()
                                                print(f"Successfully deduplicated station '{data['StationName']}' - kept newest record and deleted {len(duplicates)-1} duplicates")
                                                continue

                                        except Exception as inner_e:
                                            print(f"Error during station deduplication: {str(inner_e)}")

                                            failstation = failstation + 1
                                            transaction.abort()
                        transaction.commit()

                        # TODO: Handle other detail Carrier events, such as Stats.
                        if data['event'] == 'FSDJump':
                            id64 = data['SystemAddress']
                            res = None
                            if 'SystemAllegiance' in data:
                                res = session.query(System).filter(System.id64 == id64).one_or_none()
                            else:
                                res = session.query(System.id64).filter(System.id64 == id64).scalar()
                            if not res:
                                syscount = syscount + 1
                                newsys = System(id64=data['SystemAddress'], name=data['StarSystem'],
                                                coords={'x': data['StarPos'][0], 'y': data['StarPos'][1],
                                                        'z': data['StarPos'][2]}, date=data['timestamp'],
                                                systemAllegiance=data['SystemAllegiance'] if 'SystemAllegiance' in data
                                                else None)
                                try:
                                    session.add(newsys)
                                    session.flush()
                                    transaction.commit()
                                except DataError:
                                    print("Failed to add a system! Invalid data passed")
                                    transaction.abort()
                                except IntegrityError:
                                    transaction.abort()
                            else:
                                if 'SystemAllegiance' in data:
                                    res.systemAllegiance = data['SystemAllegiance']
                                    mark_changed(session)
                                    transaction.commit()

                        if data['event'] == 'Scan':
                            bodyid = data['SystemAddress'] + (data['BodyID'] << 55)
                            if 'AbsoluteMagnitude' in data:
                                res = session.query(Star.id64).filter(Star.id64 == bodyid).scalar() or False
                                if not res:
                                    starcount = starcount + 1
                                    newstar = Star(id64=bodyid, bodyId=data['BodyID'], name=data['BodyName'],
                                                   age=data['Age_MY'], axialTilt=data['AxialTilt'],
                                                   orbitalEccentricity=data['Eccentricity']
                                                   if 'Eccentricity' in data else None,
                                                   orbitalInclination=data['OrbitalInclination']
                                                   if 'OrbitalInclination' in data else None,
                                                   orbitalPeriod=data['OrbitalPeriod']
                                                   if 'OrbitalPeriod' in data else None,
                                                   parents=data['Parents']
                                                   if 'Parents' in data else None,
                                                   argOfPeriapsis=data['Periapsis']
                                                   if 'Periapsis' in data else None,
                                                   belts=data['Rings'] if 'Rings' in data else None,
                                                   semiMajorAxis=data['SemiMajorAxis']
                                                   if 'SemiMajorAxis' in data else None,
                                                   systemName=data['StarSystem'],
                                                   distanceToArrival=data['DistanceFromArrivalLS'],
                                                   luminosity=data['Luminosity'], solarRadius=data['Radius'],
                                                   rotationalPeriod=data['RotationPeriod'], type=data['StarType'],
                                                   solarMasses=data['StellarMass'],
                                                   subType=data['Subclass'] if 'Subclass' in data else None,
                                                   surfaceTemperature=data['SurfaceTemperature'],
                                                   isScoopable=True if data['StarType'] in __scoopable else False,
                                                   isMainStar=True if data['BodyID'] == 0 else False,
                                                   updateTime=data['timestamp'],
                                                   systemId64=data['SystemAddress'])
                                    try:
                                        session.add(newstar)
                                        transaction.commit()
                                    except DataError:
                                        print("Failed to add star - Data Error!")
                                        transaction.abort()
                                    except IntegrityError:
                                        try:
                                            r = requests.get(f"{__EDSM_url}/systems?systemName={data['SystemName']}&"
                                                             f"showId=1&showCoordinates=1&showInformation=1").json()[0]
                                            if r:
                                                system = System(id64=r['id64'], name=r['name'], coords=r['coords'])
                                                session.add(system)
                                                session.flush()
                                                transaction.commit()
                                        except IntegrityError:
                                            print("Failed to add system during missing star handling. Bah. Give up.")
                                            failstar = failstar + 1
                                            transaction.abort()
                                        except KeyError:
                                            #print("No EDSM data found.")
                                            failstar += 1
                                            transaction.abort()

                sys.stdout.flush()

        except zmq.ZMQError as e:
            print('ZMQSocketException: ' + str(e))
            proxy.command("botserv", "Absolver", f"say #rattech [\x0315SAPI\x03] EDDN error: "
                                                 f"Exiting due to exception: {str(e)}")

            sys.stdout.flush()
            subscriber.disconnect(__relayEDDN)
            time.sleep(5)


if __name__ == '__main__':
    main()
