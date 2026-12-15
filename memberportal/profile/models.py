from django.db import models
from django.utils import timezone
from datetime import timedelta, datetime
import pytz
from django.utils.timezone import make_aware
from django.contrib.auth.models import (
    BaseUserManager,
    AbstractBaseUser,
    PermissionsMixin,
)
from django.core.validators import RegexValidator
from django.conf import settings
from constance import config
from api_general.models import SiteSession
from api_admin_tools.models import PaymentPlan
import json
import uuid
import logging
from services.emails import send_single_email, send_email_to_admin
from services import sms
from django_prometheus.models import ExportModelOperationsMixin

logger = logging.getLogger("profile")

utc = pytz.UTC

LOG_TYPES = (
    ("generic", "Generic Event"),
    ("stripe", "Stripe Event"),
    ("memberbucks", "Memberbucks Updated"),
    ("spacebucks", "Spacebucks Updated"),  # the old internal name for memberbucks
    ("profile", "Member Profile Updated"),
    ("interlock", "Interlock Event"),
    ("door", "Door Event"),
    ("memberbucksdevice", "Memberbucks Event"),
    ("email", "Email Sent"),
    ("sms", "SMS Sent"),
    ("admin", "Admin Action"),
    ("error", "Unhandled Error"),
    ("xero", "Xero Event"),
)


class Log(ExportModelOperationsMixin("log"), models.Model):
    id = models.AutoField(primary_key=True)
    logtype = models.CharField(
        "Type of action/event", choices=LOG_TYPES, max_length=30, default="generic"
    )
    description = models.CharField("Description of action/event", max_length=500)
    data = models.TextField(
        "Extra data for debugging action/event", blank=True, null=True
    )
    date = models.DateTimeField(auto_now_add=True)
    door = models.ForeignKey(
        "access.Doors",
        on_delete=models.CASCADE,
        null=True,
        default=None,
        blank=True,
    )
    interlock = models.ForeignKey(
        "access.Interlock",
        on_delete=models.CASCADE,
        null=True,
        default=None,
        blank=True,
    )
    memberbucks_device = models.ForeignKey(
        "access.MemberbucksDevice",
        on_delete=models.CASCADE,
        null=True,
        default=None,
        blank=True,
    )


class UserEventLog(ExportModelOperationsMixin("user-event-log"), Log):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)

    def __str__(self):
        return f"{self.user.get_full_name()} - {self.description}"


class EventLog(ExportModelOperationsMixin("event-log"), Log):
    def __str__(self):
        if self.door:
            return f"{self.door.name} {self.logtype} log - {self.description}"
        elif self.interlock:
            return f"{self.interlock.name} {self.logtype} log - {self.description}"
        elif self.memberbucks_device:
            return f"{self.memberbucks_device.name} {self.logtype} log - {self.description}"
        else:
            return f"{self.logtype} log - {self.description}"


def log_event(
    description,
    event_type="generic",
    data="",
    door=None,
    interlock=None,
    memberbucks_device=None,
):
    EventLog(
        description=description,
        logtype="generic" if event_type is None else event_type,
        data=data,
        door=door,
        interlock=interlock,
        memberbucks_device=memberbucks_device,
    ).save()


class UserManager(BaseUserManager):
    def get_by_natural_key(self, username):
        return self.get(**{self.model.USERNAME_FIELD + "__iexact": username})

    def create_user(self, email, password=None, is_superuser=False):
        """
        Creates and saves a User with the given email and password.
        """
        if not email:
            raise ValueError("Users must have an email address")

        user = self.model(email=self.normalize_email(email))

        user.is_superuser = is_superuser
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_staffuser(self, email, password):
        """
        Creates and saves a staff user with the given email and password.
        """
        user = self.create_user(
            email,
            password=password,
        )
        user.staff = True
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password):
        """
        Creates and saves a superuser with the given email and password.
        """
        user = self.create_user(
            email,
            password=password,
            is_superuser=True,
        )
        user.staff = True
        user.admin = True
        user.save(using=self._db)
        return user


class User(ExportModelOperationsMixin("user"), AbstractBaseUser, PermissionsMixin):
    email = models.EmailField(
        verbose_name="email address",
        max_length=255,
        unique=True,
    )
    id = models.AutoField(primary_key=True)
    email_verified = models.BooleanField(default=True)
    email_is_synthetic = models.BooleanField(default=False)
    password_reset_key = models.UUIDField(default=None, blank=True, null=True)
    password_reset_expire = models.DateTimeField(default=None, blank=True, null=True)
    staff = models.BooleanField(default=False)  # an admin user for the portal
    admin = models.BooleanField(default=False)  # a portal superuser

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []  # Email & Password are required by default.

    objects = UserManager()

    def set_email(self, value):
        email = (value or "").strip()
        if (
            self.email != email
            and self.email_is_synthetic
            and "-emailexception-" not in email.lower()
        ):
            self.email_is_synthetic = False
        self.email = email

    def __str__(self):
        try:
            return f"{self.get_full_name()} ({self.profile.screen_name}) - {self.email}"
        except:
            return f"(NO PROFILE) - {self.email}"

    def get_short_name(self):
        return self.profile.get_short_name()

    def get_full_name(self):
        return self.profile.get_full_name()

    @property
    def is_staff(self):
        "Is the user a member of staff?"
        return self.staff

    @property
    def is_admin(self):
        "Is the user a admin member?"
        return self.admin

    def log_event(self, description: str, event_type, data=""):
        UserEventLog(
            description=description, logtype=event_type, user=self, data=data
        ).save()

    def __send_email(self, subject, template_vars, template_name=None):
        if self.email_is_synthetic:
            return False
        return send_single_email(
            to_email=self.email,
            subject=subject,
            template_vars=template_vars,
            user=self,
            template_name=template_name,
        )

    def email_link(
        self, subject: str, title: str, message: str, link: str, btn_text: str
    ):
        template_vars = {
            "title": title,
            "message": message,
            "link": link,
            "btn_text": btn_text,
        }

        return self.__send_email(
            subject=subject,
            template_vars=template_vars,
            template_name="email_with_button.html",
        )

    def email_notification(self, subject: str, message: str):
        template_vars = {"title": subject, "message": message}
        return self.__send_email(subject, template_vars=template_vars)

    def email_password_reset(self, link: str):
        template_vars = {"link": link}

        return self.__send_email(
            f"Reset your {config.SITE_OWNER} password",
            template_vars,
            template_name="email_password_reset.html",
        )

    def email_membership_application(self):
        subject = "Your membership application has been submitted"
        message = "Thanks for submitting your membership application! Your membership application has been submitted and you are now a 'member applicant'. Your membership will be officially accepted shortly, but we have granted site access immediately. You will receive an email confirming that your access card has been enabled. If for some reason your membership is rejected within this period, you will receive an email with further information."

        self.email_notification(subject, message)

        subject = f"A new person just became a member applicant: {self.profile.get_full_name()}"
        message = f"{self.profile.get_full_name()} just completed all steps required to sign up and is now a member applicant. Their site access has been enabled and membership will automatically be accepted within 7 days without objection."
        template_vars = {"message": message}

        return send_email_to_admin(
            subject, template_vars=template_vars, reply_to=self.email, user=self
        )

    def email_welcome(self):
        cards = (
            config.WELCOME_EMAIL_CARDS
            if config.WELCOME_EMAIL_CARDS
            else config.HOME_PAGE_CARDS
        )
        cards = json.loads(cards)

        subject = f"Welcome to {config.SITE_OWNER}"
        template_vars = {"title": subject, "cards": cards}

        if self.__send_email(
            subject=subject,
            template_vars=template_vars,
            template_name="email_welcome.html",
        ):
            return "Successfully sent welcome email to user. ✉"

        return False

    def email_disable_member(self):
        return self.email_notification(
            f"Your {config.SITE_OWNER} site access has been disabled.",
            f"Your access to {config.SITE_OWNER} has been disabled. This could be due to many reasons, but is "
            f"usually due to a failed membership payment. If this is unexpected, please let us know.",
        )

    def email_enable_member(self):
        message = f"Great news {self.profile.first_name}, your {config.SITE_OWNER} site access has been enabled."
        subject = f"Your {config.SITE_OWNER} site access has been enabled."

        return self.email_notification(subject, message)

    def reset_password(self):
        self.log_event("Password reset requested", "profile")
        self.password_reset_key = uuid.uuid4()
        self.password_reset_expire = timezone.now() + timedelta(hours=24)
        self.save()
        self.email_password_reset(
            f"{config.SITE_URL}/profile/password/reset/{self.password_reset_key}"
        )

        return True


class LegacyEmailDecision(models.Model):
    """Reviewed owner and participants for a legacy shared email address."""

    email = models.EmailField(max_length=255, unique=True)
    owner_member_id = models.PositiveBigIntegerField()
    member_ids = models.JSONField()
    updated_at = models.DateTimeField(auto_now=True)


class BillingGroup(ExportModelOperationsMixin("billing-group"), models.Model):
    """A billing group where one primary member pays for additional members via addon charges."""

    id = models.AutoField(primary_key=True)
    name = models.CharField(max_length=255)
    legacy_house_id = models.PositiveBigIntegerField(
        null=True, blank=True, unique=True, db_index=True
    )
    primary_member = models.OneToOneField(
        "Profile",
        on_delete=models.SET_NULL,
        related_name="billing_group_primary_member",
        null=True,
        blank=True,
    )

    def __str__(self):
        return f"{self.name} (primary: {self.primary_member})"

    def get_members(self):
        return self.members.all()

    def get_primary_member(self):
        return self.primary_member

    def get_head(self):
        return self.get_primary_member()

    def get_invites(self):
        return self.invitations.all()

    def get_object(self):
        members = []
        for member in self.get_members():
            members.append(
                {
                    "id": member.user.id,
                    "name": member.get_full_name(),
                    "email": member.user.email,
                    "isPrimary": member == self.primary_member,
                }
            )
        primary = self.primary_member
        return {
            "id": self.id,
            "name": self.name,
            "primaryMember": (
                {
                    "id": primary.user.id,
                    "name": primary.get_full_name(),
                    "email": primary.user.email,
                }
                if primary
                else None
            ),
            "members": members,
        }


class BillingGroupInvite(
    ExportModelOperationsMixin("billing-group-invite"), models.Model
):
    """Tracks pending invitations for non-registered users to join a billing group via email."""

    id = models.AutoField(primary_key=True)
    email = models.EmailField(max_length=255, db_index=True)
    billing_group = models.ForeignKey(
        BillingGroup, on_delete=models.CASCADE, related_name="invitations"
    )
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="sent_billing_group_invitations",
    )
    invitation_token = models.UUIDField(
        default=uuid.uuid4, unique=True, db_index=True, editable=False
    )
    created_date = models.DateTimeField(auto_now_add=True)
    expires_date = models.DateTimeField()
    accepted = models.BooleanField(default=False)
    accepted_date = models.DateTimeField(null=True, blank=True)
    invalidated = models.BooleanField(default=False)
    invalidated_date = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["email", "billing_group"]),
            models.Index(fields=["expires_date"]),
        ]
        ordering = ["-created_date"]

    def __str__(self):
        return f"Invite for {self.email} to {self.billing_group.name}"

    def save(self, *args, **kwargs):
        if self.email:
            self.email = self.email.lower()
        if not self.expires_date:
            self.expires_date = timezone.now() + timedelta(days=7)
        super().save(*args, **kwargs)

    def is_expired(self):
        return timezone.now() > self.expires_date

    def is_valid(self):
        return not self.accepted and not self.invalidated and not self.is_expired()

    def accept(self):
        self.accepted = True
        self.accepted_date = timezone.now()
        self.save()

    def invalidate(self):
        self.invalidated = True
        self.invalidated_date = timezone.now()
        self.save()


def _get_default_country():
    from constance import config as constance_config

    return getattr(constance_config, "SITE_DEFAULT_COUNTRY", "US")


class Profile(ExportModelOperationsMixin("profile"), models.Model):
    STATES = (
        ("noob", "Needs Induction"),
        ("active", "Active"),
        ("inactive", "Inactive"),
        ("accountonly", "Account only"),
    )

    SUBSCRIPTION_STATES = (
        ("inactive", "Inactive"),
        ("active", "Active"),
        ("cancelling", "Cancelling"),
        ("group_active", "Group Member (Active)"),
        ("group_inactive", "Group Member (Inactive)"),
    )

    class Meta:
        permissions = [
            ("change_staff", "Can change if the user is a staff member or not"),
            ("manage_access", "Can manage a user's access permissions"),
            ("deactivate_member", "Can deactivate or activate a member"),
            ("see_personal_details", "Can see and update a member's personal details"),
            ("manage_memberbucks_balance", "Can see and modify memberbucks balance"),
            ("member_logs", "Can see a members log"),
        ]

    id = models.AutoField(primary_key=True)
    legacy_member_id = models.PositiveBigIntegerField(
        null=True, blank=True, unique=True, db_index=True
    )
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="profile"
    )
    digital_id_token = models.UUIDField(
        "Digital ID Token", default=uuid.uuid4, null=True, blank=True
    )
    # TODO: Replace datetime.now with timezone.now to avoid naive datetime
    # warnings when USE_TZ is enabled.
    digital_id_token_expire = models.DateTimeField(
        editable=False, default=datetime.now, null=True, blank=True
    )
    created = models.DateTimeField(editable=False)
    modified = models.DateTimeField()
    screen_name = models.CharField("Screen Name", max_length=30)
    first_name = models.CharField("First Name", max_length=30)
    last_name = models.CharField("Last Name", max_length=30)
    phone_regex = RegexValidator(
        regex=r"^\+?1?\d{9,15}$",
        message="Phone number must be entered in the format: '0417123456'."
        "Up to 12 characters allowed.",
    )
    phone = models.CharField(validators=[phone_regex], max_length=12, blank=True)
    state = models.CharField(max_length=11, default="noob", choices=STATES)
    vehicle_registration_plate = models.CharField(max_length=30, blank=True, null=True)

    membership_plan = models.ForeignKey(
        PaymentPlan,
        on_delete=models.PROTECT,
        related_name="membership_plan",
        null=True,
        blank=True,
    )

    rfid = models.CharField(
        "RFID Tag", max_length=20, unique=True, null=True, blank=True
    )
    doors = models.ManyToManyField("access.Doors", blank=True)
    interlocks = models.ManyToManyField("access.Interlock", blank=True)
    memberbucks_balance = models.FloatField(default=0.0)
    last_memberbucks_purchase = models.DateTimeField(default=timezone.now)
    must_update_profile = models.BooleanField(default=False)
    exclude_from_email_export = models.BooleanField(default=False)

    last_seen = models.DateTimeField(default=None, blank=True, null=True)
    last_induction = models.DateTimeField(default=None, blank=True, null=True)

    stripe_customer_id = models.CharField(
        max_length=100, blank=True, null=True, default=""
    )
    stripe_card_expiry = models.CharField(
        max_length=10, blank=True, null=True, default=""
    )
    stripe_card_last_digits = models.CharField(
        max_length=4, blank=True, null=True, default=""
    )
    stripe_payment_method_id = models.CharField(
        max_length=100, blank=True, null=True, default=""
    )
    stripe_subscription_id = models.CharField(
        max_length=100, blank=True, null=True, default=""
    )
    subscription_status = models.CharField(
        max_length=20, default="inactive", choices=SUBSCRIPTION_STATES
    )
    subscription_first_created = models.DateTimeField(
        default=None, blank=True, null=True, editable=False
    )
    billing_group = models.ForeignKey(
        "BillingGroup",
        on_delete=models.SET_NULL,
        related_name="members",
        null=True,
        blank=True,
    )
    billing_group_invite = models.ForeignKey(
        "BillingGroup",
        on_delete=models.SET_NULL,
        related_name="members_invites",
        null=True,
        blank=True,
    )
    pending_billing_group_invite_token = models.UUIDField(
        null=True,
        blank=True,
        help_text="Temporarily stores invitation token during registration",
    )

    # Extended profile fields (migrated from legacy system)
    suffix = models.CharField(max_length=45, blank=True, default="")
    birthdate = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True, default="")
    legacy_notes = models.TextField(blank=True, default="")
    additional_contacts = models.TextField(blank=True, default="")

    # Address fields
    organization = models.CharField(max_length=255, blank=True, default="")
    address_line1 = models.CharField(max_length=100, blank=True, default="")
    address_line2 = models.CharField(max_length=100, blank=True, default="")
    city = models.CharField(max_length=100, blank=True, default="")
    address_state_province = models.CharField(max_length=100, blank=True, default="")
    country = models.CharField(max_length=100, blank=True, default=_get_default_country)
    postal_code = models.CharField(max_length=20, blank=True, default="")

    def __str__(self):
        return str(self.user)

    def has_active_subscription(self):
        """Returns True if member has an active subscription (individual or group)."""
        return self.subscription_status in ["active", "group_active"]

    def has_billing_group(self):
        """Returns True if member is part of a billing group."""
        return self.billing_group is not None

    def has_billing_group_invite(self):
        """Returns True if member has a pending billing group invitation."""
        return self.billing_group_invite is not None

    def get_effective_subscription_status(self):
        """Returns effective status considering billing group membership.
        Primary members keep their own status; secondary members derive from primary.
        """
        billing_group = getattr(self, "billing_group", None)
        if not billing_group or not billing_group.primary_member:
            return self.subscription_status

        if billing_group.primary_member == self:
            return self.subscription_status

        # Secondary member: derive from primary
        primary = billing_group.primary_member
        if primary.subscription_status == "active":
            return "group_active"
        elif primary.subscription_status in ["inactive", "cancelling"]:
            return "group_inactive"

        return self.subscription_status

    def generate_digital_id_token(self):
        self.digital_id_token = uuid.uuid4()
        self.digital_id_token_expire = make_aware(
            datetime.now() + timedelta(minutes=10)
        )
        self.save()

        return self.digital_id_token

    def validate_digital_id_token(self, token: str):
        if make_aware(
            datetime.now()
        ) < self.digital_id_token_expire and self.digital_id_token == uuid.UUID(token):
            return True

        else:
            return False

    def sync_access(self):
        for door in self.doors.all():
            door.sync()

        for interlock in self.interlocks.all():
            interlock.sync()

    def deactivate(self, request=None):
        if request:
            request.user.log_event(
                f"{request.user.profile.get_full_name()} deactivated member ({self.get_full_name()}).",
                "admin",
            )
            self.user.log_event(
                f"{request.user.profile.get_full_name()} deactivated member.",
                "admin",
            )
        else:
            self.user.log_event(
                f"system deactivated member ({self.get_full_name()}).",
                "profile",
            )

        self.user.email_disable_member()
        sms_message = sms.SMS()
        sms_message.send_deactivated_access(self.phone)
        self.state = "inactive"
        self.save()
        self.sync_access()
        return True

    def activate(self, request=None):
        if request:
            request.user.log_event(
                f"{request.user.profile.get_full_name()} activated member ({self.get_full_name()}).",
                "admin",
            )
            self.user.log_event(
                f"{request.user.profile.get_full_name()} activated member.",
                "admin",
            )
        else:
            self.user.log_event(
                f"system activated member ({self.get_full_name()})",
                "profile",
            )

        if self.state != "noob":
            sms_message = sms.SMS()
            sms_message.send_activated_access(self.phone)
            self.user.email_enable_member()

        self.state = "active"
        self.save()
        self.sync_access()
        return True

    def set_account_only(self):
        self.state = "accountonly"
        self.save()

    def email_profile_to(self, to_email: str):
        message = (
            f"{self.get_full_name()} has just signed up on the portal."
            f"Their email is {self.user.email}."
        )
        template_vars = {"title": "New member signup", "message": message}
        subject = "A new member signed up! ({})".format(self.get_full_name())

        return send_single_email(
            to_email,
            subject,
            template_vars=template_vars,
            user=self.user,
            reply_to=self.user.email,
        )

    def get_logs(self):
        return UserEventLog.objects.filter(user=self.user)

    def get_full_name(self):
        return self.first_name + " " + self.last_name

    def get_short_name(self):
        return self.first_name

    def update_last_seen(self):
        self.last_seen = timezone.now()
        return self.save()

    def update_last_induction(self):
        self.last_induction = timezone.now()
        return self.save()

    def is_signed_into_site(self):
        sessions = SiteSession.objects.filter(user=self.user, signout_date=None)

        return True if len(sessions) else False

    def get_basic_profile(self):
        """
        Returns a user's profile with a basic amount of info.
        :return: {}
        """
        return {
            "id": self.user.id,
            "admin": self.user.is_staff,
            "email": self.user.email,
            "excludeFromEmailExport": self.exclude_from_email_export,
            "registrationDate": self.created.strftime("%m/%d/%Y, %H:%M:%S"),
            "lastUpdatedProfile": self.modified.strftime("%m/%d/%Y, %H:%M:%S"),
            "screenName": self.screen_name,
            "name": {
                "first": self.first_name,
                "last": self.last_name,
                "full": self.get_full_name(),
            },
            "phone": self.phone,
            "state": self.state,
            "vehicleRegistrationPlate": self.vehicle_registration_plate,
            "rfid": self.rfid,
            "memberBucks": {
                "balance": self.memberbucks_balance,
                "lastPurchase": (
                    self.last_memberbucks_purchase.strftime("%m/%d/%Y, %H:%M:%S")
                    if self.last_memberbucks_purchase
                    else None
                ),
            },
            "updateProfileRequired": self.must_update_profile,
            "lastSeen": (
                self.last_seen.strftime("%m/%d/%Y, %H:%M:%S")
                if self.last_seen
                else None
            ),
            "lastInduction": (
                self.last_induction.strftime("%m/%d/%Y, %H:%M:%S")
                if self.last_induction
                else None
            ),
            "stripe": {
                "cardExpiry": self.stripe_card_expiry,
                "last4": self.stripe_card_last_digits,
            },
            "subscriptionStatus": self.subscription_status,
        }

    def get_admin_profile(self):
        """
        Returns get_basic_profile() extended with admin-only fields.
        :return: {}
        """
        profile = self.get_basic_profile()
        profile.update(
            {
                "suffix": self.suffix,
                "birthdate": self.birthdate.isoformat() if self.birthdate else None,
                "notes": self.notes,
                "additionalContacts": self.additional_contacts,
                "organization": self.organization,
                "addressLine1": self.address_line1,
                "addressLine2": self.address_line2,
                "city": self.city,
                "addressStateProvince": self.address_state_province,
                "country": self.country,
                "postalCode": self.postal_code,
            }
        )
        return profile

    def get_access_permissions(self, ignore_user_state=False):
        """
        returns a dictionary of the user's access permissions
        :return:
        """
        doors = []
        interlocks = []

        user_active = self.state == "active"

        if ignore_user_state:
            user_active = True

        from access.models import Doors, Interlock

        for door in Doors.objects.all():
            if door.hidden:
                continue

            if door in self.doors.all() and user_active:
                doors.append(
                    {
                        "name": door.name,
                        "access": True,
                        "id": door.id,
                        "locked_out": door.locked_out,
                        "offline": door.get_unavailable(),
                    }
                )

            else:
                doors.append(
                    {
                        "name": door.name,
                        "access": False,
                        "id": door.id,
                        "locked_out": door.locked_out,
                        "offline": door.get_unavailable(),
                    }
                )

        for interlock in Interlock.objects.all():
            if interlock.hidden:
                continue

            if interlock in self.interlocks.all() and user_active:
                interlocks.append(
                    {
                        "name": interlock.name,
                        "access": True,
                        "id": interlock.id,
                        "locked_out": interlock.locked_out,
                        "offline": interlock.get_unavailable(),
                    }
                )

            else:
                interlocks.append(
                    {
                        "name": interlock.name,
                        "access": False,
                        "id": interlock.id,
                        "locked_out": interlock.locked_out,
                        "offline": interlock.get_unavailable(),
                    }
                )

        return {"doors": doors, "interlocks": interlocks}

    def can_signup(self):
        """Checks if a member can signup. Returns {"success": True/False, "reasons": [String<list of reasons>]}"""
        required_steps = []

        # check if they were inducted recently enough
        last_inducted = self.last_induction
        furthest_previous_date = timezone.now() - timedelta(
            days=config.MAX_INDUCTION_DAYS
        )

        if config.MAX_INDUCTION_DAYS > 0 and (
            last_inducted is None or last_inducted < furthest_previous_date
        ):
            if (
                config.CANVAS_INDUCTION_ENABLED is True
                or config.MOODLE_INDUCTION_ENABLED is True
            ):
                required_steps.append("induction")

        # check if they have an RFID card assigned
        if not self.rfid:
            required_steps.append("accessCard")

        if len(required_steps):
            return {"success": False, "requiredSteps": required_steps}

        else:
            return {"success": True, "requiredSteps": []}

    def save(self, *args, **kwargs):
        """On save, update timestamps"""
        if not self.id:
            self.created = timezone.now()
        self.modified = timezone.now()
        return super(Profile, self).save(*args, **kwargs)


class BillingGroupMemberAddon(
    ExportModelOperationsMixin("billing-group-member-addon"), models.Model
):
    """Locks addon pricing at the time a member joins a billing group."""

    id = models.AutoField(primary_key=True)
    billing_group = models.ForeignKey(
        BillingGroup, on_delete=models.CASCADE, related_name="member_addons"
    )
    member = models.ForeignKey(
        Profile, on_delete=models.CASCADE, related_name="billing_group_addons"
    )
    addon = models.ForeignKey(
        "api_admin_tools.SubscriptionAddon",
        on_delete=models.CASCADE,
        related_name="billing_group_members",
    )
    locked_cost = models.IntegerField()
    locked_currency = models.CharField(max_length=3, default="aud")
    locked_interval = models.CharField(max_length=10)
    locked_interval_count = models.IntegerField(default=1)
    date_locked = models.DateTimeField(auto_now_add=True)
    stripe_subscription_item_id = models.CharField(
        max_length=255, blank=True, null=True
    )
    stripe_price_id = models.CharField(max_length=255, blank=True, null=True)

    class Meta:
        unique_together = [["billing_group", "member", "addon"]]

    def __str__(self):
        return f"{self.member.get_full_name()} in {self.billing_group.name} — {self.addon.name}"


class Shelf(ExportModelOperationsMixin("shelf"), models.Model):
    """A physical shelf that can be rented by a member."""

    STATUS_CHOICES = [
        ("available", "Available"),
        ("occupied", "Occupied"),
        ("cancelled", "Cancelled - Next Occupant Assigned"),
    ]

    id = models.AutoField(primary_key=True)
    number = models.CharField(max_length=50, unique=True)
    current_member = models.ForeignKey(
        Profile,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="current_shelves",
    )
    next_member = models.ForeignKey(
        Profile,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="next_shelves",
    )
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default="available"
    )
    start_date = models.DateField(null=True, blank=True)
    next_available_date = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["number"]

    def __str__(self):
        return f"Shelf {self.number} ({self.status})"


class ShelfRequest(ExportModelOperationsMixin("shelf-request"), models.Model):
    """Member request queue for shelf rentals."""

    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("assigned", "Assigned"),
        ("cancelled", "Cancelled"),
    ]

    id = models.AutoField(primary_key=True)
    member = models.ForeignKey(
        Profile, on_delete=models.CASCADE, related_name="shelf_requests"
    )
    quantity = models.IntegerField(default=1)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")
    requested_at = models.DateTimeField(auto_now_add=True)
    assigned_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["requested_at"]

    def __str__(self):
        return f"Shelf request by {self.member.get_full_name()} ({self.status})"


class MemberShelfAddon(ExportModelOperationsMixin("member-shelf-addon"), models.Model):
    """Locks shelf rental addon pricing at the time of assignment."""

    id = models.AutoField(primary_key=True)
    member = models.ForeignKey(
        Profile, on_delete=models.CASCADE, related_name="shelf_addons"
    )
    shelf = models.OneToOneField(Shelf, on_delete=models.CASCADE, related_name="addon")
    addon = models.ForeignKey(
        "api_admin_tools.SubscriptionAddon",
        on_delete=models.CASCADE,
        related_name="shelf_rentals",
    )
    locked_cost = models.IntegerField()
    locked_currency = models.CharField(max_length=3, default="aud")
    locked_interval = models.CharField(max_length=10)
    locked_interval_count = models.IntegerField(default=1)
    date_locked = models.DateTimeField(auto_now_add=True)
    stripe_subscription_item_id = models.CharField(
        max_length=255, blank=True, null=True
    )
    stripe_price_id = models.CharField(max_length=255, blank=True, null=True)

    def __str__(self):
        return f"Shelf {self.shelf.number} addon for {self.member.get_full_name()}"
