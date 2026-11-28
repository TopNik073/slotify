import logging


class BaseServerError(Exception):
    level = logging.NOTSET
    http_code: int
    message: str | None
    code: str | None

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str | None = None,
        level: int | None = None,
        http_code: int | None = None,
    ):
        super().__init__(message)
        self.message = message or self.message
        self.code = code or self.code
        self.level = level or self.level
        self.http_code = http_code or self.http_code


class ServerError(BaseServerError):
    level = logging.ERROR
    http_code = 500


class ClientError(BaseServerError):
    level = logging.WARNING
    http_code = 400


class NotFound(ClientError):
    http_code = 404
    code = 'not_found'
    message = 'Запрашиваемый объект не найден.'


class PermissionDenied(ClientError):
    http_code = 403
    code = 'permission_denied'
    message = 'Недостаточно прав.'


class Conflict(ClientError):
    http_code = 409
    code = 'conflict'
    message = 'Изменения конфликтуют с существующими данными.'  # noqa: RUF001


class RedisException(ClientError):
    level = logging.ERROR
    http_code = 500
    code = 'redis_exception'
    message = 'Временная ошибка хранилища сессий. Попробуйте позже.'


# --------- AUTH ---------
class EmailAlreadyExists(ClientError):
    code = 'email_exists'
    message = 'Аккаунт с таким адресом уже существует.'  # noqa: RUF001
    http_code = 409


class InvalidCredentials(ClientError):
    code = 'invalid_credentials'
    message = 'Неверный адрес почты или пароль.'


class SessionExpired(ClientError):
    code = 'session_expired'
    message = 'Сессия подтверждения истекла. Запросите новый код.'


class InvalidSessionData(ClientError):
    code = 'invalid_session_data'
    message = 'Данные сессии повреждены. Запросите новый код.'


class InvalidCode(ClientError):
    code = 'invalid_code'
    message = 'Неверный код подтверждения.'


class CodeExpired(ClientError):
    code = 'code_expired'
    message = 'Срок действия кода истёк. Запросите новый.'


class InvalidSessionType(ClientError):
    code = 'invalid_session_type'
    message = 'Неверный тип подтверждения.'


class InvalidToken(ClientError):
    http_code = 401
    code = 'invalid_token'
    message = 'Сессия истекла. Войдите снова.'


class AccountDisabled(ClientError):
    http_code = 403
    code = 'account_disabled'
    message = 'Аккаунт отключён. Обратитесь к администратору.'


class PasswordLoginUnavailable(ClientError):
    code = 'password_login_unavailable'
    message = 'Для этого аккаунта используйте вход через Google.'


# --------- BOOKING ---------
class BookingConflict(Conflict):
    code = 'booking_conflict'
    message = 'Переговорная или оборудование заняты на выбранное время.'


class InvalidBookingWindow(ClientError):
    code = 'invalid_booking_window'
    message = 'Окончание встречи должно быть позже начала.'


class BookingInPast(ClientError):
    code = 'booking_in_past'
    message = 'Нельзя бронировать или изменять прошедшую встречу.'


class BookingTooFarAhead(ClientError):
    code = 'booking_too_far_ahead'
    message = 'Дата за пределами горизонта бронирования офиса.'


class SlotNotAligned(ClientError):
    code = 'slot_not_aligned'
    message = 'Начало и окончание должны совпадать с сеткой слотов офиса.'  # noqa: RUF001


class BookingDurationNotAllowed(ClientError):
    code = 'booking_duration_not_allowed'
    message = 'Длительность встречи не соответствует ограничениям офиса.'


class OutsideWorkingHours(ClientError):
    code = 'outside_working_hours'
    message = 'Офис закрыт в выбранное время.'


class NothingToBook(ClientError):
    code = 'nothing_to_book'
    message = 'Выберите переговорную или хотя бы одну единицу оборудования.'


class ResourceInactive(ClientError):
    code = 'resource_inactive'
    message = 'Переговорная или оборудование отключены.'


class ResourceOfficeMismatch(ClientError):
    code = 'resource_office_mismatch'
    message = 'Переговорная и оборудование должны относиться к одному офису.'


class EquipmentNotMovable(ClientError):
    code = 'equipment_not_movable'
    message = 'Оборудование закреплено за другой переговорной.'


class RecurrenceNotAllowed(ClientError):
    code = 'recurrence_not_allowed'
    message = 'Проверьте число повторений и окончание серии.'


# --------- GOOGLE ---------
class GoogleAuthFailed(ClientError):
    code = 'google_auth_failed'
    message = 'Не удалось войти через Google.'  # noqa: RUF001


class GoogleStateMismatch(ClientError):
    code = 'google_state_mismatch'
    message = 'Попытка входа через Google истекла. Начните заново.'


class GoogleCalendarNotConnected(ClientError):
    code = 'google_calendar_not_connected'
    message = 'Подключите Google Календарь для синхронизации встреч.'


class GoogleApiError(ServerError):
    code = 'google_api_error'
    message = 'Google временно недоступен.'

    def __init__(
        self,
        message: str | None = None,
        *,
        status_code: int | None = None,
        code: str | None = None,
    ):
        super().__init__(message, code=code)
        # The status Google replied with, so callers can tell "already deleted" from a real failure.
        self.status_code = status_code
