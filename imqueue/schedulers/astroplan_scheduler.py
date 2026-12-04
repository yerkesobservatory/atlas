import re
import logging
from astropy.utils import iers
import pymongo

import numpy as np
import imqueue.database as database
from config import config
from typing import List, Dict
from routines import pinpoint, lookup
import telescope.ssh_telescope as Telescope

import datetime
import astropy
from astropy.time import Time
import astropy.units as u
from astropy.coordinates import SkyCoord, EarthLocation, AltAz, Angle, get_sun
from astropy.utils.iers import conf
from astropy.table import Table
conf.auto_max_age = None

import astroplan
from astroplan.scheduling import Transitioner, SequentialScheduler, Schedule, PriorityScheduler
#import astroplan.scheduling as scheduling, Transitioner, SequentialScheduler, Schedule, PriorityScheduler
from astroplan.constraints import (AtNightConstraint, AirmassConstraint, AltitudeConstraint, TimeConstraint,
                                   MoonIlluminationConstraint, MoonSeparationConstraint)
from astroplan import ObservingBlock, FixedTarget, Observer
from astroplan.plots import plot_airmass
from astroplan.plots import plot_parallactic
from astroplan.plots import plot_sky, plot_altitude
from astroplan import download_IERS_A

import warnings
from astropy.utils.exceptions import ErfaWarning, AstropyWarning
warnings.filterwarnings("ignore", category=ErfaWarning) # ignore warnings about leap seconds
warnings.filterwarnings("ignore", category=AstropyWarning, message=".*Tried to get polar motions for times after IERS data is valid.*") # Ignore polar motion warnings
warnings.filterwarnings("ignore", message="(?s).*Angular separation can depend on the direction of the transformation.*") # Ignore moon separation warnings

from pytz import timezone
#from astroplan.scheduling import Transitioner

download_IERS_A()
conf.auto_download = True
iers.IERS_Auto.open()

# same named logger configured by Executor.__init_log
log = logging.getLogger('executor')

longitude = 237.49604 * u.deg
latitude = 38.288709 * u.deg
elevation = 63.924 * u.m
location = EarthLocation.from_geodetic(longitude, latitude, elevation)

seo = Observer(name='Stone Edge Observatory',
               location=location,
               #pressure=0.615 * u.bar,
               #relative_humidity=0.11,
               #temperature=0 * u.deg_C,
               timezone=timezone('US/Pacific'),
               description="Stone Edge Observatory in Sonoma, California")



def to_table(priority_schedule, show_transitions=True, show_unused=False):
    # TODO: allow different coordinate types
    target_names = []
    start_times = []
    end_times = []
    durations = []
    ra = []
    dec = []
    config = []
    for slot in priority_schedule.slots:
        if hasattr(slot.block, 'target'):
            start_times.append(slot.start.iso)
            end_times.append(slot.end.iso)
            durations.append(slot.duration.to(u.minute).value)
            target_names.append(slot.block.target.name)
            ra.append(slot.block.target.ra)
            dec.append(slot.block.target.dec)
            config.append(slot.block.configuration)
        elif show_transitions and slot.block:
            start_times.append(slot.start.iso)
            end_times.append(slot.end.iso)
            durations.append(slot.duration.to(u.minute).value)
            target_names.append('TransitionBlock')
            ra.append('-99.')
            dec.append('-99.')
            changes = list(slot.block.components.keys())
            if 'slew_time' in changes:
                changes.remove('slew_time')
            config.append(changes)
        elif slot.block is None and show_unused:
            start_times.append(slot.start.iso)
            end_times.append(slot.end.iso)
            durations.append(slot.duration.to(u.minute).value)
            target_names.append('Unused Time')
            ra.append('-99.')
            dec.append('-99.')
            config.append('')
    print (ra, dec)
    #ra = np.array(ra).astype(np.float)
    #dec = np.array(dec).astype(np.float)
    return Table([target_names, start_times, end_times, durations,
                  (ra), (dec), config],
                 names=('target', 'start time (UTC)', 'end time (UTC)',
                        'duration (minutes)', 'ra', 'dec', 'configuration'))

def lookup(obs):
    # location of observatory
    target = obs['target']
    obs_location = location

    obs_time = Time(datetime.datetime.utcnow(), scale='utc')
    frame = astropy.coordinates.AltAz(obstime=obs_time, location=obs_location)

    # planetary bodies - TODO: Add moons
    solar_system = ['mercury','venus','moon','mars','jupiter','saturn','uranus','neptune','pluto']
    astropy.coordinates.solar_system_ephemeris.set('de432s')

    # convert it all to lowercase
    target = target.lower()

    # we have a planetary body
    if target in solar_system:
        celestial_body = astropy.coordinates.get_body(target, obs_time, obs_location)
        return (celestial_body.ra.to_string(unit=u.hour, sep=':'),
                celestial_body.dec.to_string(unit=u.degree,sep=':'))
    else: # stellar body
        try:
            target_coordinates = astropy.coordinates.SkyCoord.from_name(target)
            return FixedTarget(coord=target_coordinates,name=target+" "+obs['_id'])

        except Exception as e:
            print(e)
            return None, None

# Scheduling methods selectable with `atlas start executor --method <name>`
#   west-to-east        observe the westernmost observable target first (default)
#   order-of-submission observe the earliest submitted observable target first
#   minimize-airmass    place each observation at the time of lowest airmass
METHODS = ('west-to-east', 'order-of-submission', 'minimize-airmass')
DEFAULT_METHOD = 'west-to-east'

# read-out time (seconds) added to every exposure
READ_OUT = 1
# grid (in seconds) used by the priority scheduler (only used with minimize-airmass)
TIME_RESOLUTION = 10
# spacing (in seconds) of the time grid used to decide whether an observation is observable tonight
OBSERVABILITY_STEP = 60


def _exposure_seconds(obs: Dict, method: str) -> float:
    """ Exposure time (seconds) used to schedule an observation: at least 30 s, and
    for the priority scheduler padded so that exposure + read-out is a multiple of its time resolution.
    """
    aux = max(obs['exposure_time'], 30)
    # PriorityScheduler fails on durations that are not a multiple of its time resolution
    if method == 'minimize-airmass':
        aux = TIME_RESOLUTION*np.ceil((aux + READ_OUT)/TIME_RESOLUTION) - READ_OUT
    return aux


def _observation_constraints(obs: Dict) -> list:
    """ Constraints specific to a single observation (on top of the global ones). """
    options = obs.get('options') or {}
    local_constraints = []

    # if specified, restrict airmass, otherwise no airmass restriction
    if options.get('airmass'):
        local_constraints.append(AirmassConstraint(max=float(options['airmass'])))

    # if specified, restrict maximum moon illumination, otherwise no restriction
    if options.get('moon_illumination'):
        local_constraints.append(MoonIlluminationConstraint(max=float(options['moon_illumination'])))

    # if specified, use observations moon separation, otherwise use the default from the config
    if options.get('moon'):
        moon_sep = float(options['moon'])
    else:
        moon_sep = config.queue.moon_separation
    local_constraints.append(MoonSeparationConstraint(min=moon_sep*u.deg))

    return local_constraints


def _first_feasible_index(ok: np.ndarray, offsets: np.ndarray, duration: float, first: int = 0):
    """ Index of the first grid time (at or after index `first`) at which an observation lasting `duration`
    seconds can start and stay observable until it ends (`ok` is the observability on the grid whose
    offsets in seconds are `offsets`). Returns None if there is no such time.
    """
    for i in range(first, len(offsets)):
        end = offsets[i] + duration
        if end > offsets[-1]:
            return None
        j = np.searchsorted(offsets, end, side='right')
        if ok[i:j].all():
            return i
    return None


def _transitioner() -> Transitioner:
    """ Transitioner object with the slew rate and the duration of other transitions (e.g. filter changes). """
    slew_rate = 1*u.deg/u.second
    return Transitioner(slew_rate,
                        {'filter': {('h-alpha', '[OIII]', '[SII]', 'g-band', 'r-band', 'i-band', 'clear'): 0.16*u.second,
                                    'default': 0.1*u.second}})


def _observing_blocks(c: Dict, method: str, constraints: list = None) -> List[ObservingBlock]:
    """ The ObservingBlocks (one per filter) of an observation. """
    obs = c['obs']
    priority = (obs.get('options') or {}).get('priority')
    bpriority = float(priority) if priority else 10.
    return [ObservingBlock.from_exposures(c['target'], bpriority,
                                          _exposure_seconds(obs, method)*u.second,
                                          obs['exposure_count'],
                                          READ_OUT*u.second,
                                          configuration={'filter': filt},
                                          constraints=constraints)
            for filt in obs['filters']]


def _plan_observations(candidates: List[Dict], offsets: np.ndarray, grid: Time, method: str) -> List[Dict]:
    """ Put the observable observations in the order in which they would be observed, one after the other.

    At every step the observation that can be observed the soonest is taken; if several can be observed
    at that time, the method decides: 'west-to-east' takes the one with the largest hour angle (the
    westernmost target sets first), 'order-of-submission' the one that was submitted first.
    Observations that no longer fit once the ones before them are observed are left out.
    """
    remaining = list(candidates)
    plan = []
    current = 0
    while remaining and current < len(offsets):
        for c in remaining:
            c['start'] = _first_feasible_index(c['ok'], offsets, c['duration'], current)
        remaining = [c for c in remaining if c['start'] is not None]
        if not remaining:
            break

        first = min(c['start'] for c in remaining)
        pool = [c for c in remaining if c['start'] == first]
        for c in pool:
            c['hour_angle'] = seo.target_hour_angle(grid[first], c['target']).wrap_at(12*u.hourangle).hour
        if method == 'west-to-east':
            pool.sort(key=lambda c: -c['hour_angle'])
        else:  # order-of-submission
            pool.sort(key=lambda c: (c['obs'].get('createdAt') or datetime.datetime.min, str(c['obs']['_id'])))

        chosen = pool[0]
        # no waiting for the target to become observable: it follows the previous observation right away
        chosen['asap'] = (first == current)
        plan.append(chosen)
        remaining.remove(chosen)
        current = int(np.searchsorted(offsets, offsets[first] + chosen['duration'], side='left'))

    if method == 'west-to-east':
        log.debug('West to East order: ' + ', '.join(f'{c["obs"]["target"]} (HA {c["hour_angle"]:.2f} h)'
                                                      for c in plan))
    return plan


def _schedule_in_order(plan: List[Dict], grid: Time, method: str, window_start: Time, sunrise: Time) -> Schedule:
    """ Lay out the planned observations one after the other, per filter, as an astroplan Schedule
    (including the transitions: slews and filter changes). An observation starts as soon as the previous one is
    finished, unless it has to wait for its target to become observable.
    """
    final_schedule = Schedule(window_start, sunrise)
    transitioner = _transitioner()
    previous = None
    previous_end = window_start
    for c in plan:
        start = previous_end if c['asap'] else grid[c['start']]
        for block in _observing_blocks(c, method):
            current = max(start, previous_end)
            trans = transitioner(previous, block, current, seo) if previous is not None else None
            if trans is not None:
                if current + trans.duration + block.duration > sunrise:
                    return final_schedule
                final_schedule.insert_slot(trans.start_time, trans)
                current = current + trans.duration
            elif current + block.duration > sunrise:
                return final_schedule
            final_schedule.insert_slot(current, block)
            previous = block
            previous_end = current + block.duration
    return final_schedule


def _first_scheduled(final_schedule: Schedule, candidates: List[Dict], unobservable: List[tuple],
                     method: str) -> (Dict, float):
    """ Log the schedule, and return the first scheduled observation together with the time to wait for it.
    Observations that are not in the schedule are appended to `unobservable`.
    """
    if final_schedule is None or not final_schedule.observing_blocks:
        tab = None
        scheduled_ids = set()
    else:
        tab = to_table(final_schedule, show_transitions=True)
        log.info(f'Schedule ({method}):\n' + '\n'.join(tab.pformat(max_lines=-1, max_width=-1)))

        # first scheduled observation (ignoring transitions)
        tab = to_table(final_schedule, show_transitions=False)
        # the target name of a block is "<target> <observation id>"
        scheduled_ids = {name.split(" ")[-1] for name in tab['target']}

    for c in candidates:
        if str(c['obs']['_id']) not in scheduled_ids:
            unobservable.append((c['obs'], 'could not be fit into tonight\'s schedule'))

    if tab is None or not len(tab):
        return None, None

    idval = tab['target'][0].split(" ")[-1]
    nextobs = next(c['obs'] for c in candidates if str(c['obs']['_id']) == idval)
    wait = ((Time(tab['start time (UTC)'][0])-Time.now()).to(u.second)).value
    return nextobs, wait


def _explain_unobservable(arrays: List[np.ndarray], constraints: list, ok: np.ndarray, duration: float) -> str:
    """ Human readable reason why an observation cannot be observed tonight. """
    never = [type(c).__name__ for c, a in zip(constraints, arrays) if not a.any()]
    if never:
        return 'never satisfies ' + ', '.join(never)
    if not ok.any():
        return 'constraints are never satisfied at the same time'
    return f'observable only in windows shorter than the {duration/60:.0f} min needed'


def _log_unobservable(unobservable: List[tuple]):
    """ Log every observation that cannot be observed. """
    if not unobservable:
        return
    log.warning(f'{len(unobservable)} observation(s) cannot be observed tonight:')
    for obs, reason in unobservable:
        log.warning(f'  {obs.get("target")} ({obs.get("_id")}): {reason}')


def schedule(observations: List[Dict], session: Dict, program: Dict, method: str = DEFAULT_METHOD) -> (Dict, int):
    """ Return the next object to be imaged and the time that the executor must wait
    before imaging this observation.

    Observations that cannot be observed tonight are logged and never returned.

    Parameters
    ----------
    observations: List[Dict]
        A list of dictionaries representing the observations to be scheduled
    session: Dict
        The session that the observations are executed in
    program: Dict
        The Program object containing the configuration of this observational program
    method: str
        How to choose among the observable observations; one of METHODS:
        'west-to-east' (default) takes the observable target furthest to the west first,
        'order-of-submission' takes the earliest submitted observable target first,
        'minimize-airmass' places each observation at the time of lowest airmass.
    Returns
    -------
    obs: Dict
        The next observation to be executed, or None if nothing can be observed
    wait: int
         The time (in seconds) to wait before imaging this observation.
    Authors: apagul
    """
    if method not in METHODS:
        raise ValueError(f'Unknown scheduling method "{method}". Choose one of: {", ".join(METHODS)}')
    log.info(f'Scheduling {len(observations)} observation(s) using the "{method}" method')

    f = open('/scripts/queue/atlas/imqueue/schedulers/log_scheduler.txt', 'w')
    ############## Set up observatory ###############

    # create the list of constraints that all targets must satisfy
    time = Time.now()
    sunset_tonight = seo.sun_set_time(time, which='nearest')
    sunrise_tomorrow = seo.sun_rise_time(time, which=u'next')

    if sunrise_tomorrow < sunset_tonight:
        # Correct if next sunset is <12hrs away
        sunset_tonight = seo.sun_set_time(time, which='previous')

    log.debug(f"Current time: {time.iso}, Sunset tonight: {sunset_tonight.iso}, Sunrise tomorrow: {sunrise_tomorrow.iso}")

    global_constraints = [AltitudeConstraint(30*u.deg),
                          AtNightConstraint.twilight_astronomical(),
                          TimeConstraint(sunset_tonight, sunrise_tomorrow)]

    # the schedule window starts now (or at sunset, if that is later)
    window_start = max(sunset_tonight, time)
    span = (sunrise_tomorrow - window_start).to(u.second).value
    if span > 0:
        offsets = np.unique(np.append(np.arange(0, span, OBSERVABILITY_STEP), span))
    else:
        offsets = np.array([])
    grid = window_start + offsets*u.second
    # seconds from now to the start of the grid
    grid_wait = max((window_start - time).to(u.second).value, 0)

    # For each observation find out whether, and from when on, it can be observed tonight
    unobservable = []  # (observation, reason)
    candidates = []
    for obs in observations:

        input_obs = lookup(obs)
        if not isinstance(input_obs, FixedTarget):
            print(f'Unable to compute RA/Dec for {obs.get("target")}.')
            unobservable.append((obs, 'unable to compute RA/Dec'))
            if database.Database.is_connected:
                database.Database.observations.update_one({'_id': obs['_id']},
                                                          {'$set': {'error': 'lookup'}})
            continue

        ra = input_obs.ra.to_string(unit=u.hour, sep=':')
        dec = input_obs.dec.to_string(unit=u.degree, sep=':')
        obs['RA'] = ra
        obs['Dec'] = dec

        if database.Database.is_connected:
            database.Database.observations.update_one({'_id': obs['_id']},
                                                      {'$set': {'RA': ra, 'DEC': dec}})

        constraints = global_constraints + _observation_constraints(obs)
        duration = float(len(obs['filters'])*obs['exposure_count']*(_exposure_seconds(obs, method) + READ_OUT))

        if len(offsets) == 0:
            unobservable.append((obs, 'the night is over'))
            continue

        arrays = [np.atleast_2d(c(seo, input_obs, times=grid))[0] for c in constraints]
        ok = np.logical_and.reduce(arrays)
        start = _first_feasible_index(ok, offsets, duration)
        if start is None:
            unobservable.append((obs, _explain_unobservable(arrays, constraints, ok, duration)))
            continue

        candidates.append({'obs': obs, 'target': input_obs, 'ok': ok, 'start': start, 'duration': duration})

    if method == 'minimize-airmass':
        final_schedule = _schedule_minimize_airmass(candidates, global_constraints, sunrise_tomorrow, time, window_start)
    else:
        plan = _plan_observations(candidates, offsets, grid, method)
        final_schedule = _schedule_in_order(plan, grid, method, window_start, sunrise_tomorrow)
    nextobs, wait = _first_scheduled(final_schedule, candidates, unobservable, method)

    _log_unobservable(unobservable)

    if nextobs is None:
        log.info('No observable observations left.')
        return None

    log.info(f'Next observation: {nextobs["target"]} in {wait:.0f} s')
    return nextobs, wait


def _schedule_minimize_airmass(candidates, global_constraints, sunrise_tomorrow, time, window_start):
    """ Place each observable observation, per filter, at the time of its lowest airmass using
    astroplan's PriorityScheduler, and return the resulting Schedule (None if there is nothing to schedule).
    """
    # the schedule starts with the first thing we can observe, never in the past
    obstime_constraint = TimeConstraint(time, sunrise_tomorrow)
    blocks = []
    for c in candidates:
        # the scored (non-boolean) airmass constraint is what centers a block on its target's transit
        block_constraints = ([obstime_constraint] + _observation_constraints(c['obs']) +
                             [AirmassConstraint(max=3, boolean_constraint=False)])
        blocks += _observing_blocks(c, 'minimize-airmass', block_constraints)

    if not blocks:
        return None

    final_schedule = Schedule(window_start, sunrise_tomorrow)

    # priority scheduler: each block is placed at the time that maximizes its airmass score,
    # i.e. centered on the target's transit
    print("starting priority scheduler")
    prior_scheduler = PriorityScheduler(constraints=global_constraints,
                                        observer=seo,
                                        transitioner=_transitioner(),
                                        time_resolution=TIME_RESOLUTION*u.second)
    prior_scheduler(blocks, final_schedule)
    return final_schedule


def execute(observation: Dict, program: Dict, telescope, db) -> bool:
    """ Observe the request observation and save the data according to the parameters of the program.
    This function is provided a connected Telescope() object that should be used to execute
    the observation, and a connected MongoDB client to allow for temporary changes to be stored
    in the observation for next time.
    Parameters
    ----------
    observation: Dict
        The observation to be observed
    program: Dict
        The observing program that this observation belongs to
    telescope: Telescope
        A connected Telescope object
    db_client: pymongo.MongoClient
        A MongoClient connected to the database to allow for updating info
    Returns
    -------
    success: bool
        Returns True if successfully executed, False otherwise
    Authors: rprechelt
    """
    solar_system = ['mercury', 'venus', 'moon', 'mars',
                    'jupiter', 'saturn', 'uranus', 'neptune', 'pluto']
    too_bright = False

    # point telescope at target
    telescope.log.info(f"Slewing to {observation['target']}")

    # we must enable tracking before we start slewing
    telescope.enable_tracking()

    # try and point object roughly
    if telescope.goto_point(observation['RA'], observation['Dec']) is False:
        telescope.log.warn('Object is not currently visible. Skipping...')
        return False
    # create basename for observations
    # TODO: support observations which only have RA/Dec
    # TODO: replace _id[0:3] with number from program

    if re.search(r'\d{1,2}:\d{2}:\d{1,2}.\d{1,2} [+-]\d{1,2}:\d{2}:\d{1,2}.\d{1,2}',
                 observation.get('target')):
        split_name = observation.get('target').replace(':', '').split(' ')
        ra = split_name[0].replace(':', 'h', 1).replace(':', 'm', 1)+'s'
        dec = split_name[0].replace(':', 'd', 1).replace(':', 'm', 1)+'s'
        target_str = f'{ra}_{dec}'
    else:
        target_str = observation['target'].replace(' ', '_').replace("'", '')

    fname = '_'.join([target_str, '{filter}', str(observation.get('exposure_time'))+'s',
                      'bin'+str(observation.get('binning')
                                ), str(datetime.date.today()),
                      'seo', observation['email'].split('@')[0]])
    rawdirname = '/'.join([observation['email'].split('@')
                           [0], fname.replace('{filter}_', '')]).strip('/')
    dirname = '/'.join(['', 'home', config.telescope.username,
                        'data', rawdirname])

    # create directories
    telescope.log.info(
        'Making directory to store observations on telescope server...')
    telescope.make_dir(dirname+'/raw/science')
    telescope.make_dir(dirname+'/raw/dark')
    telescope.make_dir(dirname+'/raw/bias')
    telescope.make_dir(dirname+'/processed')

    # generate basename
    filebase = '_'.join([str(datetime.date.today()),
                         observation['email'].split('@')[0],
                         target_str])
    basename_science = f'{dirname}/raw/science/'+fname
    basename_bias = f'{dirname}/raw/bias/'+fname.replace('{filter}', 'bias')
    basename_dark = f'{dirname}/raw/dark/'+fname.replace('{filter}', 'dark')
    # we should be pointing roughly at the right place
    # now we pinpoint
    telescope.log.info('Starting telescope pinpointing...')

    if observation.get('target').lower() in solar_system:
        too_bright = True

    pinpointed = False
    if too_bright:
        pinpointed = True  # free pass for bright objects, good luck
        telescope.log.warn('Skipping pinpoint for solar system object.')
    else:
        pinpointed = pinpoint.point(
            observation['RA'], observation['Dec'], telescope, False)

    if not pinpointed:
        telescope.log.error('Pinpoint failed. Aborting observation...')
        #
        # we need to update the database status here
        #
        return False

    # extract variables
    exposure_time = observation['exposure_time']
    exposure_count = observation['exposure_count']
    binning = observation['binning']

    # do we want to take darks
    take_darks = 'dark' in observation['filters']
    filters = []
    for filt in observation['filters']:
        if filt != 'dark':
            filters.append(filt)
    # for each filter
    for filt in filters:
        telescope.log.info("looking at filters")
        # check weather - wait until weather is good
        telescope.wait_until_good()

        # if the telescope has randomly closed, open up
        telescope.open_dome()

        # check our pointing with pinpoint again
        # if pinpointable:
        #    telescope.log.debug('Re-pinpointing telescope...')
        #    pinpointable = pinpoint.point(observation['RA'], observation['Dec'], telescope)
        # else:
        #    telescope.log.debug('Doing a basic re-point...')
        #    telescope.goto_point(observation['RA'], observation['Dec'], rough=True)

        # reenable tracking
        telescope.log.debug('Enabling tracking...')
        telescope.enable_tracking()

        # keep open for filter duration - 60 seconds for pintpoint per exposure
        telescope.keep_open(exposure_time*exposure_count + 300)
        if filt == "\"[OIII]\"":
            filt_name = "OIII"
        elif filt == "\"[SII]\"":
            filt_name = "SII"
        else:
            filt_name = filt
        # take exposures!
        telescope.take_exposure(basename_science.replace(
            '{filter}', filt_name), exposure_time, exposure_count, binning, filt)
        database.Database.observations.update_one({'_id': observation['_id']}, 
                                                  {'$push': {'filenames': basename_science.replace('{filter}', filt_name)}})

    # reset filter back to clear
    telescope.log.info('Switching back to clear filter')
    telescope.change_filter('clear')

    # we are done taking science frames, let's take some bias frames to clear the CCD of any residual charge
    telescope.take_bias('/tmp/clear.fits', 10, binning)

    # take exposure_count darks
    if take_darks:
        telescope.take_dark(basename_dark, exposure_time,
                            exposure_count, binning)

    # take numbias*exposure_count biases
    telescope.take_bias(basename_bias, 10*exposure_count, binning)

    # we set the directory for the observations
   # database.Database.observations.update({'_id': observation['_id']}, {'$set': {'directory': f'{rawdirname}','starspath': f'{stars_path}'}})

    # we have finished the observation, let's update record
    # with execDate and mark it completed
    # TODO: we have to get rid of stars.uchicago.edu reference here
    database.Database.observations.update_one({'_id': observation['_id']},
                                              {'$set':
                                              {'completed': True,
                                               'execDate': datetime.datetime.now()}})
    user_path = observation['email'].split('@')[0].capitalize()
    observation_path = '_'.join([target_str, str(observation.get('exposure_time'))+'s',
                                 'bin'+str(observation.get('binning')),
                                 str(observation.get('execDate')), 'seo',
                                 str(observation['email'].split('@')[0])])
    stars_path = '/'.join([user_path,
                           fname.replace('{filter}_', '')]).strip('/')
    # we set the directory for the observations
    database.Database.observations.update_one({'_id': observation['_id']},
                                              {'$set': {'directory': f'{rawdirname}',
                                                        'starspath': f'{stars_path}'}})

    return True
