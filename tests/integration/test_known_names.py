from app.models import Customer
from app.repositories.users import names_in


def test_names_of_users_and_customers_in_a_text(session, make_user, shop):
    session.add(Customer(name="Meera_100%", email="m@example.com"))
    make_user(email="n@example.com").full_name = "Nikhil Shah"
    session.commit()
    assert names_in(session, "Hi, nikhil shah and customer 2 here") == {"Nikhil Shah", "Customer 2"}
    # Never a pattern: the signs of LIKE mean nothing here.
    assert names_in(session, "meera_100% and MeeraX100") == {"Meera_100%"}
    assert names_in(session, "MeeraX1000") == set()
